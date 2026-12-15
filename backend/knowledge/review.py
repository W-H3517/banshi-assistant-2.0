"""人工校验：管理员看过一份制度的切分预览、确认解析和切分无误后标为已校验。

只是管理状态，不影响检索，员工看不到。校验时记下当时的索引代号（generation）；重建索引会换代号，
之后这份制度显示为“待复核”，不另存状态。
"""

from sqlalchemy import select

from ..db import Document, DocumentEvent, DocumentIndex, now
from ..marks import user_names
from .curation import Tree


async def review_states(session, documents):
    """制度 ID → 校验状态：state 为 none 未校验、done 已校验、stale 校验后重建过索引；另带校验人和时间。"""
    reviewed = [doc for doc in documents if doc.reviewed_at]
    generations = dict((await session.execute(select(DocumentIndex.document_id, DocumentIndex.generation).where(
        DocumentIndex.document_id.in_([doc.id for doc in reviewed])))).all())
    names = await user_names(session, [doc.reviewed_by for doc in reviewed])
    states = {doc.id: {"state": "none"} for doc in documents}
    for doc in reviewed:
        states[doc.id] = {"state": "done" if generations[doc.id] == doc.reviewed_generation else "stale",
                          "at": doc.reviewed_at, "by": names.get(doc.reviewed_by, "")}
    return states


class Review:
    async def reviews(self):
        """全部制度的校验状态，供管理员的资料列表使用。"""
        async with self.db.sessions() as session:
            return await review_states(session, list(await session.scalars(select(Document))))

    async def set_review(self, document_ids, reviewed, actor_id):
        """把一批制度标为已校验（记下当前索引代号）或取消校验，返回它们的新状态。"""
        async with self.upload_lock, self.db.sessions() as session:
            tree = await Tree.load(session)
            tree.check(document_ids, [])
            documents = [tree.documents[key] for key in dict.fromkeys(document_ids)]
            generations = dict((await session.execute(select(DocumentIndex.document_id, DocumentIndex.generation)
                                                      .where(DocumentIndex.document_id.in_(document_ids)))).all())
            stamp = now()
            for doc in documents:
                doc.reviewed_at, doc.reviewed_by, doc.reviewed_generation = (
                    (stamp, actor_id, generations[doc.id]) if reviewed else (None, None, None))
            session.add_all(DocumentEvent(document_id=doc.id, title=tree.location(doc), actor_id=actor_id,
                                          action="review" if reviewed else "unreview") for doc in documents)
            await session.commit()
            return await review_states(session, documents)
