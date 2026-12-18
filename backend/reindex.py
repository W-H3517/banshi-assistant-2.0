"""用库中保存的原 PDF 重建检索索引：uv run --locked python -m backend.reindex [--outdated]。

默认重建全部；--outdated 只重建索引不是当前版本的（可兼容的旧版，或必须重建的）。
先逐份解析并计算向量，全部成功后在一个事务里替换派生索引；任何一步失败都不改动运行库。
原 PDF、文档 ID、账号、会话、经验和片段标记保留；切分与原来完全相同的制度保留人工校验。
须在后端停止时运行（端口被占用则拒绝）。可兼容的旧版也可以不停后端，在知识库里选中重建。
"""

import argparse
import asyncio
import hashlib
import time
from pathlib import Path

from sqlalchemy import select, text

from .config import Settings, parse_options
from .db import Database, Document, DocumentIndex
from .indexing import INDEX_VERSION
from .knowledge import KnowledgeBase
from .preflight import PORT, check_port

LEGACY_TABLES = ("chunks", "document_parses")  # 更早的索引表，替换时一并移除


async def rebuild(db, settings, outdated=False):
    kb = await KnowledgeBase.create(db, settings)
    statement = select(Document.id, Document.filename, Document.sha256, Document.original, Document.kind).order_by(Document.id)
    if outdated:
        statement = statement.outerjoin(DocumentIndex).where(
            DocumentIndex.version.is_(None) | (DocumentIndex.version != INDEX_VERSION))
    async with db.sessions() as session:
        originals = (await session.execute(statement)).all()
    if not originals:
        kb.close()
        print(f"所有制度的索引都已是当前版本（{INDEX_VERSION}），无需重建。", flush=True)
        return

    timings = []

    async def prepare(number, document_id, filename, digest, raw, kind):
        # 最多同时解析 PARSE_WORKERS 份；结果按原顺序收集。
        async with kb.parse_slots:
            print(f"[{number}/{len(originals)}] 解析及建立向量：{filename}", flush=True)
            _, snapshot, vectors, timing = await kb.prepare_timed(filename, raw, kind)
        pages, scanned = len(snapshot["meta"]["pages"]), len(snapshot["meta"]["ocr_pages"])
        timings.append((pages, scanned, timing))
        print(f"    {pages} 页（扫描 {scanned} 页）：解析识别和切分 {timing['parse']:.1f} 秒，"
              f"向量 {timing['embed']:.1f} 秒", flush=True)
        return document_id, digest, snapshot, vectors

    started = time.perf_counter()
    try:
        prepared = await asyncio.gather(*(prepare(number, *row) for number, row in enumerate(originals, 1)))
    finally:
        kb.close()
    # 同时解析多份时各份用时有重叠，合计会大于实际用时。
    print(f"共 {sum(t[0] for t in timings)} 页（扫描 {sum(t[1] for t in timings)} 页），"
          f"解析识别和切分合计 {sum(t[2]['parse'] for t in timings):.0f} 秒，"
          f"向量合计 {sum(t[2]['embed'] for t in timings):.0f} 秒；实际用时 {time.perf_counter() - started:.0f} 秒。"
          "扫描页识别结果已缓存，只改规则时下次重建不再识别。", flush=True)
    async with db.sessions() as session:
        # SQLite 显式写事务，避免检查与替换之间有上传/删除穿插；异常（含删除后的异常）均回滚。
        await session.execute(text("BEGIN IMMEDIATE"))
        try:
            documents = {d.id: d for d in await session.scalars(select(Document))}
            if any(documents.get(key) is None or documents[key].sha256 != digest for key, digest, *_ in prepared) or (
                    not outdated and len(documents) != len(prepared)):
                raise ValueError("重建期间资料有变化，已取消替换；请重新运行")
            stored = (await session.execute(select(Document.sha256, Document.original))).all()
            if any(hashlib.sha256(raw).hexdigest() != digest for digest, raw in stored):
                raise ValueError("原 PDF 与记录的哈希不符，已取消替换")
            if not outdated:
                for legacy in LEGACY_TABLES:
                    await session.execute(text(f"DROP TABLE IF EXISTS {legacy}"))
            # 显示名由管理员维护，重建不改；只换片段和索引，片段 ID 全部换新，标记按正文重新挂上。
            unchanged = 0
            for document_id, _, snapshot, vectors in prepared:
                unchanged += await kb.replace_index(session, documents[document_id], snapshot, vectors)
            await session.commit()
        except BaseException:
            await session.rollback()
            raise
    print(f"已重建 {len(prepared)} 份索引（其中 {unchanged} 份切分与原来相同），"
          "原 PDF、文档 ID、账号、会话和经验保留。", flush=True)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Settings().data_dir)
    parser.add_argument("--outdated", action="store_true", help="只重建索引不是当前版本的制度")
    args = parser.parse_args()
    # 不加载外部聊天密钥；只从 .env 读解析提速配置。
    settings = Settings(data_dir=args.data_dir, **parse_options())
    db = Database(settings)
    if check_port():
        raise SystemExit(f"后端正在运行（端口 {PORT} 被占用），请先停止后端再重建。")
    try:
        # 与后端启动相同：建表，并把异常退出遗留的“生成中”会话标为中断，避免挡住重建。
        await db.initialize()
        await rebuild(db, settings, args.outdated)
    finally:
        await db.engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
