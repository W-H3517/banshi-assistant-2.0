"""正文混合检索：BM25 与向量两路排名按阅读单元融合，并附带命中文件的规则卡。"""

import asyncio
import logging
import re

import jieba
import numpy as np
from rank_bm25 import BM25Okapi
from sqlalchemy import select

from ..db import Chunk, Document, DocumentIndex
from .outline import STALE, find_outline, load_outlines, normalize_label
from .tables import render_table_hit

logger = logging.getLogger(__name__)
jieba.setLogLevel(logging.WARNING)
STOP_WORDS = {"的", "了", "和", "是", "在", "要", "有", "我", "你", "请", "什么", "哪些", "怎么",
              "如何", "是否", "可以", "需要", "多少", "一个", "这个", "进行", "关于"}
MAX_RESULTS = 6
MAX_SEARCH_QUERIES = 4
BATCH_RESULTS_PER_QUERY = 5
RANK_DEPTH = 20  # 每路排名参与融合的阅读单元数
# 这是候选召回阈值，不是“有制度依据”的判定；由 Agent 核对片段是否支持结论。
MIN_SIMILARITY = 0.40
# 每个查询至少返回前 KEEP_AT_LEAST 组；其后相似度比最高者低出 SIMILARITY_GAP 以上的不返回，
# 关键词排名前 KEEP_AT_LEAST 的阅读单元（条号、地名等字面命中）除外。
# 按表格问答评测定的值：正确条目与第一组的差距最大为 0.116，取 0.15 留余量。
KEEP_AT_LEAST = 3
SIMILARITY_GAP = 0.15
# 以冒号或问号结尾的命中是导语或问题（“具体如下：”“如何报销？”），要点在后文：
# 附上同一文件紧随其后的阅读单元，累计到 FOLLOW_CHARS 字为止。
LEAD_IN = re.compile(r"[：:？?]\s*$")
FOLLOW_CHARS = 800
FOLLOW_UNITS = 12
LAST_LEVEL_MIN = 3  # 末级去掉标点后至少这么长，才与正文开头比较是否重复
SHARED_PATH_MIN = 10  # 上级路径至少这么长才换成编号，短路径直接写出更易读


# 分词器：jieba 默认词典加上管理员维护的术语词典（如“公务卡”，否则会被切成“公务”并丢掉单字“卡”）。
# 改词典时整个换掉而不是在全局词典里增删，删掉的词不会残留，也不会误删 jieba 自带的词。
tokenizer = jieba.dt


def load_glossary(words):
    """用默认词典加 words 新建分词器并替换当前的；读默认词典约一秒，调用方放到线程里。"""
    global tokenizer
    if not words:
        tokenizer = jieba.dt  # 默认分词器从不加词，词典清空时直接换回
        return
    fresh = jieba.Tokenizer()
    fresh.initialize()
    for word in words:
        fresh.add_word(word)
    tokenizer = fresh


def terms(text, precise=False):
    """检索词：默认用搜索模式细分（长词再拆出短词）；precise=True 只取精确分词的完整词。"""
    words = tokenizer.cut(text) if precise else tokenizer.cut_for_search(text)
    return [word.casefold() for word in words
            if word not in STOP_WORDS and re.search(r"\w", word) and len(word) > 1]


def fingerprint(text):
    """忽略空白与标点的内容指纹，用于识别不同文件里转载的同一段内容。"""
    return re.sub(r"[\W_]+", "", text).casefold()


def source_levels(hit):
    """命中的上级路径与条目路径；末级与正文开头相同时省略末级，整表正文已写明所属时都省略。"""
    chapter, article = hit["source"]["chapter"], hit["source"]["article"]
    full = " / ".join(filter(None, (chapter, article)))
    if full and f"所属：{full}\n" in hit["content"]:
        return "", ""
    levels = full.split(" / ")
    # 只看编号的短末级（如“（三）”剩“三”）会误配“三个月…”这类正文，不按重复处理。
    last = fingerprint(levels[-1])
    if len(last) >= LAST_LEVEL_MIN and fingerprint(hit["content"]).startswith(last):
        if article:
            article = " / ".join(article.split(" / ")[:-1])
        else:
            chapter = " / ".join(chapter.split(" / ")[:-1])
    return chapter, article


def shared_paths(hits):
    """同一次返回里被多条命中共用的上级路径只列一次，编号为 p1、p2…。

    每条命中取与其他命中共用的最长上级路径（不短于 SHARED_PATH_MIN 字）；
    返回 {章节路径: 改写后的路径} 和 {编号: 共用路径}。"""
    chapters = [source_levels(hit)[0] for hit in hits]
    counts = {}
    for chapter in set(chapters):
        levels = chapter.split(" / ")
        for depth in range(1, len(levels) + 1):
            prefix = " / ".join(levels[:depth])
            counts[prefix] = counts.get(prefix, 0) + chapters.count(chapter)
    keys, rewritten = {}, {}
    for chapter in chapters:
        levels = chapter.split(" / ")
        for depth in range(len(levels), 0, -1):
            prefix = " / ".join(levels[:depth])
            if counts[prefix] > 1 and len(prefix) >= SHARED_PATH_MIN:
                key = keys.setdefault(prefix, f"p{len(keys) + 1}")
                rewritten[chapter] = " / ".join([key, *levels[depth:]])
                break
    # 共用路径之间也有包含关系时，较长的一条写成“p2 / （一）差旅费”，上级只出现一次。
    paths = {}
    for prefix, key in keys.items():
        parent = max((other for other in keys if prefix.startswith(other + " / ")), key=len, default=None)
        paths[key] = f"{keys[parent]}{prefix[len(parent):]}" if parent else prefix
    return rewritten, paths


def compact(hit, multiple, shared):
    """交给模型的命中条目：只保留定位、引用和正文，默认状态不输出。"""
    item = {"id": hit["id"], "node_id": hit["node_id"], "pages": hit["pages"],
            "citation": hit["citation"]}
    chapter, article = source_levels(hit)
    if path := " / ".join(filter(None, (shared.get(chapter, chapter), article))):
        item["path"] = path
    if hit["article_id"] and hit["article_id"] != hit["node_id"]:
        item["article_id"] = hit["article_id"]
    if hit["kind"] == "table_row":
        item["kind"] = "table_row"
    elif hit["kind"] == "table":
        # 整表片段已含全部行；信息卡只有表名、列和行标识，需用 query_table 查具体行。
        item["kind"] = "table" if hit["excerpt_complete"] else "table_card"
    elif hit.get("followed"):
        item["followed"] = True  # 正文后附有同一文件紧随其后的内容
    elif not hit["excerpt_complete"]:
        item["partial"] = True  # 只是所属段落的一部分，可按 node_id 补读
    if hit["boundary_status"] != "confirmed":
        item["boundary_uncertain"] = hit["boundary_reasons"]
    if hit["warnings"]:
        item["warnings"] = hit["warnings"]
    if hit["also_in"]:
        item["also_in"] = hit["also_in"]
    if multiple:
        item["matched_queries"] = hit["matched_queries"]
    item["content"] = hit["content"]
    return item


def cut_weak(hits):
    """相对截断：前 KEEP_AT_LEAST 组之后，向量相似度比最高者低出 SIMILARITY_GAP 以上、
    且不是关键词前几名的，不再凑数返回。"""
    if not hits:
        return hits
    best = max(h["similarity"] for h in hits)
    return hits[:KEEP_AT_LEAST] + [
        h for h in hits[KEEP_AT_LEAST:]
        if best - h["similarity"] <= SIMILARITY_GAP or h.get("lexical_rank", RANK_DEPTH) < KEEP_AT_LEAST]


def merge_table_copies(hits):
    """不同文件收录的同一张大表只保留先命中的一条，其余记入 also_in。

    同一张表须单位、列名一致（两份文件的表名常不同，不比较表名），且筛出的行内容相同；
    没有筛到行时比较行标识的开头部分。"""
    owners, kept = {}, []
    for hit in hits:
        rows = "".join(row["text"] for row in hit.get("table_rows", []))
        content = rows or hit.get("row_keys", "")[:120]
        mark = fingerprint(hit["signature"] + content) if content else ""
        owner = owners.get(mark) if mark else None
        if owner is None:
            if mark:
                owners[mark] = hit
            kept.append(hit)
            continue
        owner["also_in"].append({"id": hit["id"], "title": hit["title"], "node_id": hit["node_id"],
                                 "pages": hit["pages"], "citation": hit["citation"]})
    return kept


def merge_table_rows(item, hit):
    """多查询命中同一张大表时，合并各查询筛出的行。"""
    known = {row["row"] for row in item["table_rows"]}
    item["table_rows"] = item["table_rows"] + [r for r in hit["table_rows"] if r["row"] not in known]
    item["pages"] = sorted({r["page"] for r in item["table_rows"]}) or item["pages"]
    item["page"] = item["pages"][0]
    item["citation"] = f"/api/documents/{item['id']}#page={item['page']}"
    item["warnings"] = list(dict.fromkeys(item["warnings"] + hit["warnings"]))
    item["content"] = render_table_hit(item)


def match_reference(name, library):
    """按名称匹配被引用的文件，允许省略“（修订）”后缀；不推断版本效力。"""
    wanted = normalize_label(name)
    matched = [document_id for document_id, title, filename in library
               if wanted in (normalize_label(title),
                             normalize_label(re.sub(r"[（(]修订[）)]$", "", title)),
                             normalize_label(filename.removesuffix(".pdf")))]
    return {"title": name, "document_ids": matched,
            "status": "matched" if len(matched) == 1 else "ambiguous" if matched else "not_matched",
            "note": "按名称匹配，允许省略修订后缀，不推断版本效力；未匹配时不能借用其他文件金额"}


class Search:
    async def search(self, query, document_id=None, node_id=None):
        query = query.strip()
        if not query:
            return []
        if len(query) > 300:
            raise ValueError("搜索内容不能超过 300 字，请使用一个具体问题")
        allowed = None
        if node_id:
            scope = await find_outline(self.db, node_id)
            if document_id and scope.document_id != document_id:
                raise ValueError(STALE)
            document_id, parent = scope.document_id, scope.node(node_id)["id"]
            allowed = {node["id"] for node in scope.nodes if scope.within(node, parent)}
        # 管理员标为不参与检索的片段不进候选。
        statement = select(Chunk.id, Chunk.document_id, Chunk.node_id, Chunk.content, Chunk.vector).where(
            Chunk.excluded.is_(False)).order_by(Chunk.document_id, Chunk.ordinal)
        if document_id:
            statement = statement.where(Chunk.document_id == document_id)
        async with self.db.sessions() as session:
            rows = [row for row in await session.execute(statement)
                    if allowed is None or row.node_id in allowed]
        if not rows:
            return []
        ranked, fused, similarity, lexical = await asyncio.to_thread(self.rank, query, rows)
        groups, owners, repeats = {}, {}, {}
        # 内容相同的片段归入入库顺序最早的一份文件。两份的向量只差浮点误差，按相似度谁先谁后
        # 随查询而变；固定归属后，同一段对话里多次命中也落在同一份文件上。
        canonical = {}
        for index in sorted(ranked):
            canonical.setdefault(fingerprint(rows[index].content), index)
        for index in ranked:
            row = rows[index]
            if row.node_id in groups:
                if row is not groups[row.node_id][0]:
                    groups[row.node_id].append(row)
                continue
            # 名额按候选位置计：内容相同的阅读单元（如两份文件收录同一张表）并入先命中的一条，
            # 也占一个位置，去重后不再用后面的候选补足。
            if row.node_id in repeats or len(groups) + len(repeats) >= MAX_RESULTS:
                continue
            owner = owners.get(mark := fingerprint(row.content))
            if owner is None:
                first = rows[canonical[mark]]
                groups[first.node_id] = [first]
                owner = owners[mark] = first.node_id
            if owner != row.node_id:
                repeats[row.node_id] = (owner, row)
        # 只为最终命中读取片段明细和所属文档的结构。
        shown = [group[0] for group in groups.values()] + [row for _, row in repeats.values()]
        async with self.db.sessions() as session:
            details = dict((await session.execute(select(Chunk.id, Chunk.detail).where(
                Chunk.id.in_([row.id for row in shown])))).all())
        outlines = await load_outlines(self.db, {row.document_id for row in shown})
        also = {}
        for owner, row in repeats.values():
            pages = details[row.id]["pages"]
            also.setdefault(owner, []).append({
                "id": row.document_id, "title": outlines[row.document_id].title,
                "node_id": row.node_id, "pages": pages,
                "citation": outlines[row.document_id].citation(pages[0])})
        hits = []
        for group in groups.values():
            first = group[0]
            outline, detail = outlines[first.document_id], details[first.id]
            node = outline.node(first.node_id)
            article = outline.article(node)
            whole = detail["start"] == 0 and detail["end"] == node["length"]
            hits.append({
                "also_in": also.get(first.node_id, []),
                "id": first.document_id, "title": outline.title, "chunk_id": first.id,
                "node_id": node["id"], "article_id": article["id"] if article else None,
                "matched_chunk_ids": [row.id for row in group], "page": detail["pages"][0],
                "pages": detail["pages"], "content": detail.get("expanded", first.content), "source": detail["source"],
                "kind": node["kind"], "unit_id": node["unit_id"],
                "excerpt_complete": node["kind"] != "table_row" and whole,
                "boundary_status": node["boundary_status"],
                "boundary_reasons": node["boundary_reasons"],
                "citation": outline.citation(detail["pages"][0]),
                "warnings": outline.warnings(detail["pages"]) + detail["warnings"]})
            hits[-1].update(score=fused[first.node_id], similarity=similarity[first.node_id])
            if first.node_id in lexical:
                hits[-1]["lexical_rank"] = lexical[first.node_id]
            if node["kind"] == "table" and not whole:
                hits[-1].update(big_table=True, table_id=node["table_id"], label=node["label"])
        # 表内筛行先用完整词（“办公用品”），筛不到再用细分词，避免碎片词误配“办公用房”。
        hits = cut_weak(hits)
        hits = await self.attach_following(hits, outlines)
        await self.attach_table_rows(hits, [terms(query, precise=True), terms(query)])
        hits = merge_table_copies(hits)
        logger.info("正文检索 candidates=%d groups=%d", len(rows), len(hits))
        return hits

    async def attach_following(self, hits, outlines):
        """导语或问题式命中附上同一上级条目内的后文，章节变化处写出章节名；页码并入后文所在页。

        后文已完整包含的其他命中不再单列；大表在后文里只有信息卡，其命中仍保留以附筛出的行。"""
        targets = [hit for hit in hits if hit["kind"] not in ("table", "table_row")
                   and LEAD_IN.search(hit["content"])]
        if not targets:
            return hits
        covered = set()
        async with self.db.sessions() as session:
            for hit in targets:
                outline = outlines[hit["id"]]
                scope = outline.node(hit["node_id"])["parent_id"]
                start = await session.scalar(select(Chunk.ordinal).where(Chunk.id == hit["chunk_id"]))
                following = (await session.execute(
                    select(Chunk.node_id, Chunk.content, Chunk.detail)
                    .where(Chunk.document_id == hit["id"], Chunk.ordinal > start, Chunk.excluded.is_(False))
                    .order_by(Chunk.ordinal).limit(FOLLOW_UNITS * 4))).all()
                seen, whole, parts, pages, size = {hit["node_id"]}, set(), [], set(hit["pages"]), 0
                chapter = hit["source"]["chapter"]
                for node_id, content, detail in following:
                    if node_id in seen:
                        continue  # 同一阅读单元拆出的后续片段、表格的逐行片段
                    if (size >= FOLLOW_CHARS or len(seen) > FOLLOW_UNITS
                            or (scope and not outline.within(outline.node(node_id), scope))):
                        break
                    seen.add(node_id)
                    text = detail.get("expanded", content)
                    if (detail["kind"] not in ("table", "table_row") or "expanded" in detail
                            or detail.get("table_whole")):
                        whole.add(node_id)
                    if detail["source"]["chapter"] != chapter:
                        chapter = detail["source"]["chapter"]
                        if chapter:
                            text = chapter.split(" / ")[-1] + "\n" + text
                    parts.append(text)
                    pages.update(detail["pages"])
                    size += len(text)
                if parts:
                    hit["content"] += "\n\n【后文】\n" + "\n\n".join(parts)
                    hit["pages"] = sorted(pages)
                    hit["followed"] = True
                    covered.update(whole)
        return [hit for hit in hits if hit.get("followed") or hit["node_id"] not in covered]

    def rank(self, query, rows):
        for row in rows:
            if row.id not in self.term_cache:
                self.term_cache[row.id] = terms(row.content)
        corpus = [self.term_cache[row.id] for row in rows]
        query_terms = terms(query)
        lexical = BM25Okapi(corpus).get_scores(query_terms) if any(corpus) else np.zeros(len(rows))
        query_vector = self.embeddings.query(query)
        matrix = np.stack([np.frombuffer(row.vector, dtype=np.float32) for row in rows])
        similarities = matrix @ query_vector
        lexical_order = sorted(
            (i for i, words in enumerate(corpus) if set(words).intersection(query_terms)),
            key=lambda i: -lexical[i],
        )
        # 稳定排序：内容相同的片段并列时按入库顺序，归属哪份文件在各次查询间一致。
        semantic_order = [int(i) for i in np.argsort(-similarities, kind="stable")
                          if similarities[i] >= MIN_SIMILARITY]
        scores, candidates, places = {}, set(), []
        # 每路先限制阅读单元数；同一单元的多个子片段只贡献一次排名。
        for ranking in (lexical_order, semantic_order):
            groups = {}
            places.append(groups)
            for index in ranking:
                key = rows[index].node_id
                if key not in groups:
                    if len(groups) == RANK_DEPTH:
                        continue
                    groups[key] = len(groups) + 1
                    scores[key] = scores.get(key, 0) + 1 / (60 + groups[key])
                candidates.add(index)
        order = sorted(candidates,
                       key=lambda i: (-scores[rows[i].node_id], -float(similarities[i]), i))
        best = {}  # 阅读单元内各片段的最高向量相似度
        for i in candidates:
            key = rows[i].node_id
            best[key] = max(best.get(key, -1.0), float(similarities[i]))
        # 关键词路的名次（从 0 起），供相对截断保留字面命中靠前的单元。
        lexical = {key: place - 1 for key, place in places[0].items()}
        return order, scores, best, lexical

    async def search_bundle(self, queries, document_id=None, node_id=None, sent_cards=None):
        """Agent 用的检索：最多四个查询轮流合并，返回精简条目和尚未提供过的规则卡。

        sent_cards 是本次对话已提供过规则卡的文件 ID 集合，会就地补入本次新提供的文件。
        """
        if not isinstance(queries, list) or not 1 <= len(queries) <= MAX_SEARCH_QUERIES:
            raise ValueError(f"搜索须提供1至{MAX_SEARCH_QUERIES}个查询")
        if any(not isinstance(q, str) or not q.strip() or len(q) > 300 for q in queries):
            raise ValueError("每个查询须为1至300字")
        queries = [q.strip() for q in queries]
        if len(set(queries)) != len(queries):
            raise ValueError("查询不能重复")
        groups = [await self.search(q, document_id, node_id) for q in queries]
        selected, marks = {}, {}
        # 限制送给模型的条目总数；按取到的候选位置计数，重复命中也占位置，去重后不再补位。
        limit = MAX_RESULTS if len(queries) == 1 else BATCH_RESULTS_PER_QUERY * len(queries)
        picked = 0
        # 轮流取每个查询的候选，避免一个子问题挤掉其他子问题；内容相同的只保留先取到的一条。
        for rank in range(MAX_RESULTS):
            for hits in groups:
                if rank < len(hits) and picked < limit:
                    picked += 1
                    hit = hits[rank]
                    if marks.setdefault(fingerprint(hit["content"]), hit["node_id"]) == hit["node_id"]:
                        if hit["node_id"] in selected and hit.get("table_rows"):
                            merge_table_rows(selected[hit["node_id"]], hit)
                        selected.setdefault(hit["node_id"], dict(hit))
        hits = list(selected.values())
        for item in hits:
            item["matched_queries"] = [i for i, hits in enumerate(groups)
                                        if any(h["node_id"] == item["node_id"] for h in hits)]
        documents = {hit["id"]: hit["title"] for hit in hits}
        sent_cards = set() if sent_cards is None else sent_cards
        fresh = {key: title for key, title in documents.items() if key not in sent_cards}
        sent_cards.update(fresh)
        shared, paths = shared_paths(hits)
        result = {
            "documents": documents | {other["id"]: other["title"]
                                      for hit in hits for other in hit["also_in"]},
            **({"paths": paths} if paths else {}),
            "items": [compact(hit, len(queries) > 1, shared) for hit in hits],
            "experiences": await self.search_experiences(queries),
            "rule_cards": await self.rule_cards(fresh),
            "queries": queries,
            "query_results": [{"query": q, "returned": sum(i in h["matched_queries"] for h in hits)}
                              for i, q in enumerate(queries)],
            "note": "命中数不表示依据齐全；规则卡为原文摘录，不保证自动识别所有效力关系。金额仍需核对适用范围与计算规则。"}
        if forms := await self.search_forms(queries, document_id):
            result["forms"] = forms
        if len(fresh) < len(documents):
            result["rule_cards_sent_before"] = [title for key, title in documents.items()
                                                if key not in fresh]
        return result

    async def rule_cards(self, documents):
        """命中文件各附一张规则卡；外部文件指向按名称在全库中匹配。"""
        if not documents:
            return []
        ids = list(documents)
        async with self.db.sessions() as session:
            library = (await session.execute(
                select(Document.id, Document.title, Document.filename))).all()
            cards = dict((await session.execute(select(
                DocumentIndex.document_id, DocumentIndex.rules,
            ).where(DocumentIndex.document_id.in_(ids)))).all())
        return [{"id": key, "title": title, "note": cards[key]["note"],
                "rules": [{**{field: rule[field] for field in (
                    "kinds", "content", "node_id", "pages", "boundary_status", "scope_path",
                )}, "id": key, "title": title,
                            "citation": f"/api/documents/{key}#page={rule['pages'][0]}",
                            "references": [match_reference(name, library)
                                           for name in rule["references"]]}
                           for rule in cards[key]["rules"]]}
                for key, title in documents.items()]
