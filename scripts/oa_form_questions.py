"""OA 表单反推测评问题：逐张读取表单 PDF，请院内 Qwen4 说明用途、审批环节并提出同事可能问的问题，
结果写成 Excel（问题清单 + 表单读取明细），兼作“模型能否读懂表单 PDF”的测试。

用法（项目根目录，本机运行；表单内容只在本机处理）：
    uv run --locked python scripts/oa_form_questions.py <表单文件夹> [--dry-run] [--mode image|text]

表单文件夹下按分类建子文件夹（人事审批、办公室管理、财务管理……），每个子文件夹里放该类表单 PDF；
子文件夹名即“分类”（PDF 直接放在表单文件夹下时分类留空）；“相关表单”取模型从表单内容识别出的名称，
文件名只记在明细页，不提供给模型。

读取方式（--mode）：
    image  一律把页面渲染成图片发给模型，不附文字（默认）。OA 打印出的表单 PDF 文字层往往只有浏览器页眉，
           正文标题和栏目抽不出来，所以不按文字层判断
    text   只抽文字层（含表格），用来和图片对比测试；扫描件会抽不到内容
图片只用 CPU 渲染，每张表单最多发前 5 页（服务端每请求上限 5 张），长边 2048 像素。

每张表单的模型结果缓存在 data/eval/oa-forms/cache/，重跑只补没做完或失败的表单（--force 全部重做）；
Excel 写到 data/eval/oa-forms/。data/eval/ 已被 Git 忽略。
"""

import argparse
import asyncio
import hashlib
import io
import json
import os
import re
import sys
import time
from base64 import b64encode
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.stdout.reconfigure(encoding="utf-8")

import openai
import pdfplumber
import pypdfium2 as pdfium
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation

from backend.config import ROOT, Settings
from backend.models import vllm_http_client

OUT_DIR = ROOT / "data/eval/oa-forms"
CACHE_DIR = OUT_DIR / "cache"
MAX_IMAGES = 5
MAX_EDGE = 2048
MAX_TEXT_CHARS = 12000  # 文字层太长时截断，表单通常远少于此
PROMPT_VERSION = "v3"  # 改了提示词就改版本号，旧缓存自动失效

SYSTEM = """你是单位办公室的老员工，熟悉 OA 里各类审批表单。用户会给你一张 OA 表单（文字或图片），
请只依据表单上能看到的内容作答，看不到的不要编。"""

TASK = """这是一张 OA 表单{category}。{note}

注意：表单是空白模板，里面常有占位符，例如“XXX”“××××”“202X年X月”“[项目名称]”“请输入……”“例：……”、
下划线或空白的待填栏、示范填写的样例数据。这些是给填表人看的提示或待填内容，不是真实信息：
理解表单时要分辨出来，不要把样例当成规定，也不要照抄进问题；标题里带占位符的（如“XX项目结题申请表”），
表单名称按它代表的一类表单来写（如“项目结题申请表”）。

请输出一个 JSON 对象（不要输出其他内容），字段如下：
{{
  "表单名称": "这张表单的规范名称，以表单上印的标题为准，去掉占位符；表单上没有标题就按内容概括一个",
  "表单标题原文": "表单上印的标题原样照抄（含占位符），看不到就写空字符串",
  "看到的主要栏目": ["表单上的主要填写栏目，按出现顺序，最多 15 个，原样照抄"],
  "用途": "什么情况下要用这张表单，一两句话",
  "审批环节": ["表单上看得出的审批/签字环节，按先后顺序，例如 部门负责人意见、分管领导审批；表单上没有就给空列表"],
  "可能的负责部门": "最可能受理或归口管理这张表单的部门，一个即可；判断不了写空字符串",
  "问题": ["3 到 5 个同事可能会问的问题"],
  "看不清或不确定": "看不清的地方、拿不准是不是占位符的地方，没有就写空字符串",
  "无法识别原因": "认得出是什么表单就写空字符串"
}}

如果看不出这是什么表单（比如只看到空表格，没有标题也没有能说明用途的栏目），不要硬编：
“表单名称”写空字符串，“问题”给空列表，在“无法识别原因”里说明看到了什么。
任何情况下都不要提关于 PDF、文件本身或 OA 系统操作的问题（如“打开看不到标题怎么办”“文字复制不出来”）。

“问题”的要求：
1. 这些问题会脱离表单单独拿去问办事助手，所以每个问题都要能独立看懂：不要用“这张表”“这个表”“该表单”指代，
   要说出具体的事情或表单名；
2. 第一个问题从同事手头的具体事情出发，问该填哪张表或走什么流程，用同事平时的口语，
   例如“市场化项目做完了要办结题，填哪张表？”；
3. 其余问题要贴合这张表单特有的栏目、审批环节和适用情形来问，例如某个专门栏目怎么填、某个审批环节为什么要过、
   和名称相近的表单怎么区分；不要问“哪几栏必填”“要附什么材料”“多久能批”这种换一张表也成立的通用问题，
   除非表单上确实有对应的专门要求；
4. 用同事的口吻，一句话一个问题，不要带答案。"""


def page_texts(path):
    """逐页抽文字；有表格时附上按行拼接的表格内容，便于模型看清栏目与填写项的对应。"""
    texts = []
    with pdfplumber.open(path) as pdf:
        for page in pdf.pages:
            parts = [page.extract_text() or ""]
            for table in page.extract_tables():
                rows = [" | ".join((cell or "").replace("\n", " ") for cell in row) for row in table]
                parts.append("【表格】\n" + "\n".join(rows))
            texts.append("\n".join(parts).strip())
    return texts


def render_pages(path, count):
    """前 count 页渲染为 JPEG（长边 MAX_EDGE 像素，CPU 渲染）。"""
    images = []
    pdf = pdfium.PdfDocument(path)
    try:
        for index in range(count):
            page = pdf[index]
            width, height = page.get_size()
            bitmap = page.render(scale=MAX_EDGE / max(width, height))
            buffer = io.BytesIO()
            bitmap.to_pil().convert("RGB").save(buffer, "JPEG", quality=85, optimize=True)
            images.append(buffer.getvalue())
    finally:
        pdf.close()
    return images


def read_form(path, mode):
    """返回 (读取方式, 页数, 文字, 图片列表, 说明)。"""
    if mode == "text":
        texts = page_texts(path)
        text = "\n\n".join(f"—— 第 {i} 页 ——\n{t}" for i, t in enumerate(texts, 1))
        note = "以下是从 PDF 文字层抽出的内容。" + ("（内容过长，已截断）" if len(text) > MAX_TEXT_CHARS else "")
        return "文字层", len(texts), text[:MAX_TEXT_CHARS], [], note
    pdf = pdfium.PdfDocument(path)
    pages = len(pdf)
    pdf.close()
    count = min(pages, MAX_IMAGES)
    note = f"以下是表单的页面图片（共 {pages} 页" + (f"，只附前 {count} 页）。" if pages > count else "）。")
    return "图片", pages, "", render_pages(path, count), note


def parse_json(content):
    match = re.search(r"\{.*\}", content, re.DOTALL)
    if not match:
        raise ValueError("回复里没有 JSON")
    data = json.loads(match.group(0))
    questions = data.get("问题")
    if not isinstance(questions, list) or not (questions or data.get("无法识别原因")):
        raise ValueError("JSON 里既没有问题列表，也没有说明无法识别的原因")
    return data


async def ask_model(client, settings, category, text, images, note):
    content = [{"type": "text", "text": TASK.format(category=f"，属于 OA「{category}」类" if category else "", note=note)
                + (f"\n\n{text}" if text else "")}]
    content += [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b64encode(image).decode()}}
                for image in images]
    effort = settings.vllm_reasoning_effort
    response = await client.chat.completions.create(
        model=settings.model, max_tokens=16384, temperature=0.3,
        extra_body={"chat_template_kwargs": {"reasoning_effort": effort}} if effort else None,
        messages=[{"role": "system", "content": SYSTEM}, {"role": "user", "content": content}])
    choice = response.choices[0]
    return choice.message.content or "", choice.finish_reason, response.usage


def cache_path(path, mode):
    digest = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    return CACHE_DIR / f"{digest}-{mode}-{PROMPT_VERSION}.json"


async def process(form, args, client, settings, limit, position, total):
    category, path = form
    name = path.name
    target = cache_path(path, args.mode)
    if target.exists() and not args.force:
        cached = json.loads(target.read_text(encoding="utf-8"))
        if not cached.get("错误"):
            return cached
    async with limit:
        started = time.perf_counter()
        record = {"分类": category, "文件名": name, "文件": str(path), "读取方式": "", "页数": 0}
        try:
            kind, pages, text, images, note = await asyncio.to_thread(read_form, path, args.mode)
            record.update(读取方式=kind, 页数=pages, 发送图片数=len(images), 发送文字字数=len(text))
            if args.mode == "text" and not text.strip():
                raise ValueError("没有文字层，--mode text 读不到内容")
            for attempt in (1, 2):  # JSON 不合格时重问一次
                content, finish, usage = await ask_model(client, settings, category, text, images, note)
                record.update(输入token=usage.prompt_tokens, 输出token=usage.completion_tokens)
                try:
                    record["结果"] = parse_json(content)
                    break
                except ValueError as error:
                    if attempt == 2:
                        raise ValueError(f"{error}（finish_reason={finish}）：{content[:200]!r}") from None
            record["错误"] = ""
        except Exception as error:  # noqa: BLE001 — 单张失败记进明细，不影响其他表单
            record["错误"] = f"{type(error).__name__}: {error}"
        record["用时秒"] = round(time.perf_counter() - started, 1)
        target.write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
        if record["错误"]:
            status = "失败 · " + record["错误"][:120]
        elif record["结果"].get("无法识别原因"):
            status = "未识别 · " + record["结果"]["无法识别原因"][:120]
        else:
            status = f"{form_name(record)}，{len(record['结果']['问题'])} 个问题"
        print(f"[{position}/{total}] {category or '未分类'}/{name}（{record['读取方式']}，{record['用时秒']} 秒）{status}",
              flush=True)
        return record


def form_name(record):
    """问题清单里的“相关表单”：模型识别出的名称；没识别出时退回文件名并标注。"""
    return (record.get("结果") or {}).get("表单名称") or f"（未识别）{Path(record['文件名']).stem}"


HEADER_FILL = PatternFill("solid", fgColor="DDEBF7")
WRAP = Alignment(wrap_text=True, vertical="top")


def write_sheet(sheet, headers, widths, rows, judge_column):
    sheet.append(headers)
    for cell in sheet[1]:
        cell.font, cell.fill, cell.alignment = Font(bold=True), HEADER_FILL, WRAP
    for row in rows:
        sheet.append(row)
    for letter, width in zip("ABCDEFGHIJKLMNOPQRSTUVWXYZ", widths):
        sheet.column_dimensions[letter].width = width
    for row in sheet.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = WRAP
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    check = DataValidation(type="list", formula1='"对,部分对,不对"', allow_blank=True)
    sheet.add_data_validation(check)
    check.add(f"{judge_column}2:{judge_column}{max(len(rows) + 1, 2)}")


def write_excel(records, target):
    book = Workbook()
    questions = book.active
    questions.title = "OA表单衍生补充问题"
    rows, number = [], 0
    for record in records:
        if record["错误"]:
            continue
        result = record["结果"]
        for question in result["问题"]:
            number += 1
            rows.append([number, record["分类"], form_name(record), question, "", "",
                         result.get("可能的负责部门", ""), ""])
    write_sheet(questions, ["序号", "分类", "相关表单", "问题", "答案要点", "备注/答案提供人", "可能的负责部门",
                            "模型是否读对"], [6, 12, 30, 48, 36, 16, 16, 12], rows, "H")

    detail = book.create_sheet("表单读取明细")
    rows = []
    for index, record in enumerate(records, 1):
        result = record.get("结果") or {}
        rows.append([index, record["分类"], record["文件名"], form_name(record) if result else "",
                     record["读取方式"], record["页数"], result.get("表单标题原文", ""), "、".join(result.get("看到的主要栏目", [])),
                     result.get("用途", ""), " → ".join(result.get("审批环节", [])),
                     result.get("可能的负责部门", ""), result.get("看不清或不确定", ""), result.get("无法识别原因", ""), record["错误"],
                     record.get("用时秒", ""), record.get("输入token", ""), record.get("输出token", ""), ""])
    write_sheet(detail, ["序号", "分类", "文件名", "识别出的表单名称", "读取方式", "页数", "表单标题原文", "模型读到的主要栏目",
                         "用途（什么情况下用）", "审批环节", "可能的负责部门", "看不清或不确定", "无法识别原因", "错误",
                         "用时（秒）", "输入 token", "输出 token", "模型是否读对"],
                [6, 12, 16, 28, 12, 6, 28, 50, 40, 40, 16, 30, 30, 30, 9, 10, 10, 12], rows, "R")
    target.parent.mkdir(parents=True, exist_ok=True)
    book.save(target)


def find_forms(folder):
    forms = sorted(("" if path.parent == folder else path.parent.name, path) for path in folder.rglob("*")
                   if path.is_file() and path.suffix.lower() == ".pdf")
    others = sorted(path.relative_to(folder) for path in folder.rglob("*")
                    if path.is_file() and path.suffix.lower() != ".pdf")
    return forms, others


async def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("folder", type=Path, help="表单文件夹，下设各分类子文件夹")
    parser.add_argument("--mode", choices=("image", "text"), default="image")
    parser.add_argument("--dry-run", action="store_true", help="只列出每张表单的页数和读取方式，不调模型")
    parser.add_argument("--force", action="store_true", help="忽略缓存，全部重新请求模型")
    parser.add_argument("--workers", type=int, default=2, help="同时请求模型的表单数，默认 2")
    parser.add_argument("--limit", type=int, default=0, help="只处理前 N 张，试跑用")
    parser.add_argument("--effort", choices=("off", "low", "high", "xhigh"),
                        help="思考强度，只对本脚本生效；不填用 .env 的 VLLM_REASONING_EFFORT，那里也没填就用服务端默认（high）")
    args = parser.parse_args()

    forms, others = find_forms(args.folder)
    if args.limit:
        forms = forms[:args.limit]
    counts = {}
    for category, _ in forms:
        counts[category] = counts.get(category, 0) + 1
    print(f"共 {len(forms)} 张 PDF：" + "，".join(f"{c or '未分类'} {n}" for c, n in counts.items()))
    if others:
        print(f"跳过非 PDF 文件 {len(others)} 个：" + "，".join(map(str, others[:10])) + ("……" if len(others) > 10 else ""))

    if args.dry_run:
        for category, path in forms:
            kind, pages, text, images, _ = read_form(path, args.mode)
            print(f"  {category or '未分类'}/{path.name}：{pages} 页，{kind}"
                  + (f"，文字 {len(text)} 字" if text else f"，{len(images)} 张图"))
        return 0

    os.environ["MODEL_PROVIDER"] = "vllm"
    settings = Settings.load()
    if args.effort:
        settings.vllm_reasoning_effort = args.effort
    print(f"思考强度：{settings.vllm_reasoning_effort or '服务端默认（high）'}")
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    http_client = vllm_http_client(settings.vllm_ca_cert)
    client = openai.AsyncOpenAI(base_url=settings.vllm_base_url, api_key=settings.api_key,
                                http_client=http_client, max_retries=1)
    limit = asyncio.Semaphore(args.workers)
    try:
        records = await asyncio.gather(*(process(form, args, client, settings, limit, i, len(forms))
                                         for i, form in enumerate(forms, 1)))
    finally:
        await http_client.aclose()

    target = OUT_DIR / f"OA表单衍生问题-{args.mode}-{datetime.now():%Y%m%d-%H%M}.xlsx"
    write_excel(records, target)
    failed = [r for r in records if r["错误"]]
    total_questions = sum(len(r["结果"]["问题"]) for r in records if not r["错误"])
    print(f"\n完成：{len(records) - len(failed)} 张成功，{len(failed)} 张失败，共 {total_questions} 个问题。")
    print(f"Excel：{target}")
    if failed:
        print("失败的表单重跑本命令即可只补这些（成功的用缓存）。")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
