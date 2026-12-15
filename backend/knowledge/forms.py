"""填表模板的检索入口：模板名、所属制度、附件号和栏目参与检索，命中后模型用看原页看模板图片。"""

import asyncio

import numpy as np
from rank_bm25 import BM25Okapi
from sqlalchemy import delete, select

from ..db import Document, FormTemplate, FormTemplateEvent
from .search import terms

MAX_FORMS = 2  # 一次搜索最多附带的模板条数
EMBED_CHARS = 400  # 入口文字算向量时只取前这么多字，保证不超过嵌入模型的 512 token


def entry_text(title, name, attachment, fields):
    """模板的检索入口文字。"""
    return "\n".join(filter(None, [name, f"所属制度：{title}", attachment, "栏目：" + "、".join(fields)]))


def form_view(template, title):
    pages = list(range(template.first_page, template.last_page + 1))
    return {"id": template.document_id, "form_id": template.id, "title": title, "name": template.name,
            "attachment": template.attachment, "fields": template.fields, "pages": pages,
            "citation": f"/api/documents/{template.document_id}#page={template.first_page}"}


def public_template(template, names, title=None):
    result = {"id": template.id, "document_id": template.document_id, "first_page": template.first_page,
              "last_page": template.last_page, "name": template.name, "attachment": template.attachment,
              "fields": template.fields, "updated_at": template.updated_at,
              "updated_by": names.get(template.updated_by, "")}
    return result if title is None else {**result, "document_title": title}


def describe(template):
    pages = (f"第 {template.first_page} 页" if template.first_page == template.last_page
             else f"第 {template.first_page}～{template.last_page} 页")
    return f"{template.name}（{pages}）"


class Forms:
    async def form_vector(self, title, name, attachment, fields):
        text = entry_text(title, name, attachment, fields)[:EMBED_CHARS]
        vector, = await asyncio.to_thread(self.embeddings.passages, [{"content": text}])
        return vector.tobytes()

    async def template_pages(self, document_id):
        """一份文档里标为填表模板的页码。"""
        async with self.db.sessions() as session:
            ranges = (await session.execute(select(FormTemplate.first_page, FormTemplate.last_page).where(
                FormTemplate.document_id == document_id))).all()
        return {page for first, last in ranges for page in range(first, last + 1)}

    async def search_forms(self, queries, document_id=None):
        statement = select(FormTemplate, Document.title).join(Document).order_by(FormTemplate.id)
        if document_id:
            statement = statement.where(FormTemplate.document_id == document_id)
        async with self.db.sessions() as session:
            rows = (await session.execute(statement)).all()
        if not rows:
            return []
        order = await asyncio.to_thread(self.rank_forms, queries, rows)
        return [form_view(*rows[i]) for i in order]

    def rank_forms(self, queries, rows):
        """与经验检索同一套做法：必须有词法交集，再按词法和向量的 RRF 排序；各查询轮流取，最多 MAX_FORMS 条。"""
        corpus = [terms(entry_text(title, t.name, t.attachment, t.fields)) for t, title in rows]
        matrix = np.stack([np.frombuffer(t.vector, dtype=np.float32) for t, _ in rows])
        bm25 = BM25Okapi(corpus) if any(corpus) else None
        groups = []
        for query in queries:
            words = set(terms(query))
            similarity = matrix @ self.embeddings.query(query)
            lexical = bm25.get_scores(list(words)) if bm25 else np.zeros(len(rows))
            candidates = [i for i, tokens in enumerate(corpus) if words.intersection(tokens)]
            scores = dict.fromkeys(candidates, 0.0)
            for ranking in (sorted(candidates, key=lambda i: -lexical[i]),
                            sorted(candidates, key=lambda i: -similarity[i])):
                for rank, i in enumerate(ranking):
                    scores[i] += 1 / (60 + rank + 1)
            groups.append(sorted(candidates, key=lambda i: (-scores[i], -similarity[i], i)))
        chosen = []
        for rank in range(MAX_FORMS):
            for group in groups:
                if rank < len(group) and group[rank] not in chosen and len(chosen) < MAX_FORMS:
                    chosen.append(group[rank])
        return chosen


async def delete_templates(session, document_ids):
    """删除文档时一并删除它们的模板和操作记录。"""
    await session.execute(delete(FormTemplateEvent).where(FormTemplateEvent.document_id.in_(document_ids)))
    await session.execute(delete(FormTemplate).where(FormTemplate.document_id.in_(document_ids)))
