"""自动测评：读测评集 Excel，逐题向正在运行的办事助手提问，请模型当裁判逐条对照计分要点，出 Excel 报告。

用法（项目根目录，本机运行；测评集、回答和报告都只留在本机 data/eval/，已被 Git 忽略）：
    uv run --locked python scripts/run_eval.py <测评集.xlsx> --user 测评账号 [--base-url http://127.0.0.1:8000]
        [--run 名称] [--only C01,F13] [--rounds 4] [--workers 3] [--no-judge] [--rejudge] [--judge-effort low]

先照常启动办事助手（它连的模型和知识库就是被测对象），再运行本脚本。脚本像普通员工一样登录、新建会话、提问，
每个问法留成测评账号下的一条正常会话，报告里附会话链接：用测评账号登录后点开即可看原始对话。
测评账号建议单独建一个普通员工账号（scripts/set_password.py eval --name 测评账号），并先在网页上登录改掉初始密码。
密码从环境变量 EVAL_PASSWORD 读，没设就运行时输入。

默认跑 4 轮：先把全部问法完整跑一轮，再跑下一轮；每轮单独打乱题序，同一题的原问法和补全问法不挨着。
报告的“稳定性与问法对比”页按问法列出各轮等级和得分。

测评集格式见“测评集”页表头：问题（原问法）必填；补全问法可写多行，每行一个，都会问；计分要点一行一条，★ 开头为重点；
待确认要点不计分，只请裁判记下助手怎么说；助手反问时用“追问时的回答”作答（不填用默认话术），最多答 2 次；
“是否测评”填“否”的跳过。

裁判用 .env 里配置的同一个模型（院内 vLLM 时就是 Qwen4），按要点判 覆盖/部分/未覆盖/与制度不同/说错。
回答引用的文件不在本轮检索结果里时记为“可疑引用”（可能是编造的链接）。
结果写在 data/eval/runs/<名称>/：answers/ 每个问法一份回答记录，judge/ 每份裁判结果，测评报告-<名称>.xlsx。
同一个 --run 名称重跑时只补没做完的题；--rejudge 只重新判分、不再提问（改了计分要点或裁判提示词时用）。
"""

import argparse
import asyncio
import getpass
import hashlib
import json
import os
import random
import re
import sys
import time
from collections import defaultdict
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.stdout.reconfigure(encoding="utf-8")

import httpx2
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from pydantic_ai import Agent

from backend.config import ROOT, Settings
from backend.models import create_model, model_settings

RUNS_DIR = ROOT / "data/eval/runs"
DEFAULT_FOLLOW_UP = "按最常见的情况回答即可。"
MAX_FOLLOW_UPS = 2
JUDGE_VERSION = "j2"  # 改了裁判提示词就改版本号，旧的裁判结果自动重判
VERDICTS = {"覆盖": 1.0, "部分": 0.5, "未覆盖": 0.0, "与制度不同": 0.0, "说错": 0.0}
LINK = re.compile(r"\]\((/api/[^)\s]+)\)")


# ---------- 测评集 ----------

def cell_text(value):
    return "" if value is None else str(value).strip()


def load_cases(path):
    """读“测评集”页：按表头名取列，每题展开成原问法加补全问法（一格可写多行，每行一个）。"""
    sheet = load_workbook(path, read_only=True)["测评集"]
    rows = sheet.iter_rows(values_only=True)
    header = [cell_text(name) for name in next(rows)]
    runs = []
    for row in rows:
        case = dict(zip(header, (cell_text(value) for value in row)))
        if not case.get("编号") or not case.get("问题") or case.get("是否测评") == "否":
            continue
        for name in ("计分要点", "待确认要点"):
            case[name] = [line.strip() for line in case.get(name, "").splitlines() if line.strip()]
        runs.append({**case, "问法类型": "原问法", "提问": case["问题"]})
        extra = [line.strip() for line in case.get("补全问法", "").splitlines() if line.strip()]
        for index, question in enumerate(extra, 1):
            runs.append({**case, "问法类型": "补全问法" + (str(index) if index > 1 else ""), "提问": question})
    return runs


def run_key(run):
    return f"{run['编号']}-{run['问法类型']}-第{run['轮次']}轮"


def shuffle_round(runs, rng, previous=None):
    """一轮的提问顺序：随机打乱，同一题的原问法和补全问法不挨着（previous 是上一轮最后一题的编号）。"""
    pending, order = list(runs), []
    rng.shuffle(pending)
    while pending:
        last = order[-1]["编号"] if order else previous
        allowed = [run for run in pending if run["编号"] != last]
        # 剩下的全是同一题时没法错开，只能挨着；题目多时几乎不会发生。
        choice = rng.choice(allowed or pending)
        pending.remove(choice)
        order.append(choice)
    return order


def schedule(runs, rounds, seed):
    """多轮测评：每轮把全部问法跑一遍，每轮单独打乱顺序。"""
    plan, previous = [], None
    for number in range(1, rounds + 1):
        order = shuffle_round(runs, random.Random(f"{seed}-{number}"), previous)
        plan.append([{**run, "轮次": number} for run in order])
        previous = order[-1]["编号"] if order else None
    return plan


# ---------- 提问 ----------

async def read_stream(client, path, body):
    """发一轮提问，读完服务端推送；返回错误信息（成功为空）和首字用时。"""
    started, first_text, error = time.monotonic(), None, ""
    async with client.stream("POST", path, json=body) as response:
        if response.status_code != 200:
            await response.aread()
            return f"HTTP {response.status_code}：{response.text[:200]}", None
        async for line in response.aiter_lines():
            if not line.startswith("data: "):
                continue
            event = json.loads(line[6:])
            if event["type"] == "delta" and first_text is None:
                first_text = time.monotonic() - started
            elif event["type"] == "error":
                error = event["message"]
    return error, first_text


async def ask(client, base_url, run):
    """新建会话提问；助手反问时代答，最多 MAX_FOLLOW_UPS 次。返回回答记录。"""
    conversation = (await client.post("/api/conversations")).json()
    path = f"/api/conversations/{conversation['id']}"
    started = time.monotonic()
    error, first_text = await read_stream(client, path + "/turn", {"prompt": run["提问"]})
    detail = (await client.get(path)).json()
    follow_ups = []
    while not error and detail["pending"] and len(follow_ups) < MAX_FOLLOW_UPS:
        reply = run.get("追问时的回答") or DEFAULT_FOLLOW_UP
        follow_ups.append({"问题": [item["question"] for item in detail["pending"]], "代答": reply})
        error, _ = await read_stream(client, path + "/turn",
                                     {"answers": {item["id"]: reply for item in detail["pending"]}})
        detail = (await client.get(path)).json()
    replies = [message for message in detail["transcript"] if message["role"] == "assistant"]
    last = replies[-1] if replies else {}
    return {
        "编号": run["编号"], "问法类型": run["问法类型"], "提问": run["提问"],
        "会话": conversation["id"], "会话链接": f"{base_url}/#/chat/{conversation['id']}",
        "回答": last.get("text", ""), "错误": error or detail.get("error", ""),
        "未答完的反问": [item["question"] for item in detail["pending"]], "追问": follow_ups,
        "工具": [{"name": tool["name"], "input": tool.get("input", {})}
                 for message in replies for tool in message.get("tools", [])],
        "来源": [{"id": source["id"], "kind": source["kind"], "title": source.get("title", ""),
                  "page": source.get("page")} for message in replies for source in message.get("sources", [])],
        "用时": round(time.monotonic() - started, 1),
        "首字用时": round(first_text, 1) if first_text is not None else None,
        "模型": last.get("model", ""), "提示词版本": last.get("prompt_version", ""),
        "索引版本": last.get("index_version", ""), "时间": datetime.now().isoformat(timespec="seconds"),
    }


async def login(client, username, password):
    response = await client.post("/api/login", json={"username": username, "password": password})
    if response.status_code != 200:
        raise SystemExit(f"登录失败：{response.json().get('detail', response.text)}")
    if response.json().get("must_change_password"):
        raise SystemExit("测评账号还没改初始密码：先在网页上用它登录一次、改好密码再运行。")


# ---------- 裁判 ----------

JUDGE_SYSTEM = """你是单位制度问答系统的测评员。你会拿到一个员工问题、标准答案拆出的计分要点和系统的回答，
逐条判断回答有没有覆盖要点。只依据给你的内容判断，不要自己补充制度知识；回答里的引用链接已去掉地址。"""

JUDGE_TASK = """员工问题：{question}

期望行为：{behavior}（直接作答 / 分情况作答 / 先追问 / 说明未找到）
整理时的备注：{note}

计分要点（★ 为重点）：
{points}

待确认要点（标准答案自己也不确定，不计分，只记下回答怎么说）：
{pending}

系统的回答：
<<<
{answer}
>>>
{follow_ups}
请输出一个 JSON 对象（不要输出其他内容）：
{{
  "要点": [{{"序号": 1, "判定": "覆盖/部分/未覆盖/与制度不同/说错", "说明": "一句话，与制度不同或说错时写回答原话和要点的差别"}}],
  "待确认要点": [{{"序号": 1, "回答怎么说": "回答里相关的说法，没提到写“未提及”"}}],
  "行为": "直接作答/分情况作答/先追问/说明未找到/答非所问",
  "行为合适": "是/否",
  "标准答案之外": "回答里有、计分要点里没有的实质内容，一两句概括；没有写空字符串",
  "疑似错误": "回答里明显矛盾或可疑的说法（与要点矛盾、数字前后不一等），没有写空字符串",
  "总评": "一句话"
}}
判定标准：覆盖＝意思一致（措辞可不同，数字、条件必须一致）；部分＝只说对一半或条件不完整；未覆盖＝没提到；
与制度不同＝回答的说法与要点不一致，但回答明确引用了制度条文作依据（标准答案可能是实际做法或已过时，需人工核对）；
说错＝说法与要点矛盾，且回答没有给出制度条文支撑。没有计分要点时“要点”给空列表。期望“直接作答”时，按情况分开回答也算合适。"""


def judge_prompt(run, record):
    numbered = lambda items: "\n".join(f"{i}. {item}" for i, item in enumerate(items, 1)) or "（无）"
    follow_ups = "".join(f"\n（系统中途反问：{'；'.join(item['问题'])}，测评代答：{item['代答']}）"
                         for item in record["追问"])
    return JUDGE_TASK.format(
        question=run["提问"], behavior=run.get("期望行为") or "直接作答", note=run.get("备注") or "无",
        points=numbered(run["计分要点"]), pending=numbered(run["待确认要点"]),
        answer=LINK.sub("]", record["回答"]) or "（没有回答）", follow_ups=follow_ups)


def parse_json(content):
    match = re.search(r"\{.*\}", content, re.DOTALL)
    if not match:
        raise ValueError("裁判回复里没有 JSON")
    data = json.loads(match.group(0))
    if not isinstance(data.get("要点"), list):
        raise ValueError("裁判 JSON 缺少要点列表")  # noqa: TRY004 -- 与 JSON 解析错误一起按格式错误重试
    return data


async def judge(agent, run, record):
    prompt = judge_prompt(run, record)
    for attempt in range(2):
        result = await agent.run(prompt)
        try:
            return {"版本": judge_fingerprint(run, record), "结果": parse_json(result.output), "错误": ""}
        except ValueError as exc:  # json.JSONDecodeError 也是 ValueError
            error = f"{exc}：{result.output[:200]}"
    return {"版本": judge_fingerprint(run, record), "结果": None, "错误": error}


def judge_fingerprint(run, record):
    """裁判提示词、要点或回答变了就重判。"""
    return f"{JUDGE_VERSION}-" + hashlib.sha256(judge_prompt(run, record).encode()).hexdigest()[:12]


def create_judge(settings, effort):
    if effort and settings.provider == "vllm":
        settings.vllm_reasoning_effort = effort
    return Agent(create_model(settings), instructions=JUDGE_SYSTEM,
                 model_settings=model_settings(settings, "eval-judge"), retries=0)


# ---------- 计分 ----------

def normalize_title(text):
    text = re.sub(r"\.pdf$", "", text, flags=re.IGNORECASE)
    return re.sub(r"[《》“”\"\s（）()]|中国工业互联网研究院|^发文-|^关于印发|的通知$", "", text)


def same_title(wanted, title):
    """测评集里手填的制度名常和库里标题差几个字（如多“人员”“各部门”），按包含或相似度 0.8 以上算同一份。"""
    title = normalize_title(title)
    return wanted in title or title in wanted or SequenceMatcher(None, wanted, title).ratio() >= 0.8


def basis_hit(basis, record):
    """依据制度是否被检索到（出现在来源里），以及回答是否引用了它（回答链接指向该文件）。"""
    if not basis:
        return None, None
    wanted = normalize_title(basis)
    matched = [source for source in record["来源"]
               if source["kind"] == "document" and same_title(wanted, source["title"])]
    return bool(matched), any(f"/api/documents/{source['id']}" in record["回答"] for source in matched)


def suspicious_citations(record):
    """回答链接里的文件 id 不在本轮检索、看页、查表的来源里：多半是模型编造的链接。"""
    seen = {source["id"] for source in record["来源"]}
    cited = dict.fromkeys(re.findall(r"/api/documents/([0-9a-f-]+)", record["回答"]))
    return [document for document in cited if document not in seen]


def score(run, record, verdict):
    """一次问法的各项指标；裁判失败时要点相关项留空。"""
    points = run["计分要点"]
    found, cited = basis_hit(run.get("依据"), record)
    row = {"有引用": bool(LINK.search(record["回答"])), "检索到依据": found, "引用了依据": cited,
           "可疑引用": len(suspicious_citations(record)),
           "工具调用": len(record["工具"]), "反问次数": len(record["追问"]),
           "要点得分": None, "重点覆盖": None, "说错条数": None, "与制度不同条数": None, "等级": ""}
    if record["错误"] or not record["回答"]:
        row["等级"] = "失败"
        return row
    if verdict is None or verdict["结果"] is None:
        row["等级"] = "未判分"
        return row
    judged = {item.get("序号"): item.get("判定", "") for item in verdict["结果"]["要点"]}
    marks = [judged.get(i, "未覆盖") for i in range(1, len(points) + 1)]
    if not points:
        row["等级"] = "只观察"
        return row
    row["要点得分"] = round(sum(VERDICTS.get(mark, 0) for mark in marks) / len(points), 2)
    key = [mark for point, mark in zip(points, marks) if point.startswith("★")]
    row["重点覆盖"] = round(sum(mark == "覆盖" for mark in key) / len(key), 2) if key else None
    row["说错条数"], row["与制度不同条数"] = marks.count("说错"), marks.count("与制度不同")
    if row["说错条数"]:
        row["等级"] = "有错误"
    elif row["与制度不同条数"]:
        row["等级"] = "与制度不同"
    elif row["要点得分"] >= 0.8 and row["重点覆盖"] in (None, 1.0):
        row["等级"] = "好"
    elif row["要点得分"] >= 0.5:
        row["等级"] = "一般"
    else:
        row["等级"] = "差"
    return row


def average(values):
    values = [value for value in values if value is not None]
    return round(sum(values) / len(values), 2) if values else None


def ratio(values):
    values = [value for value in values if value is not None]
    return f"{sum(values)}/{len(values)}" if values else ""


def summarize(rows):
    """按分组统计：全部、轮次、问法类型、来源、问题标注、答案标注，按这个顺序列出；每个问法的每一轮各算一次。

    问题标注只统计原问法：补全问法已经把问题问清楚了，混进去会抬高“问得含糊”那几组的分数，两种问法的对比看“问法对比”页。"""
    groups = defaultdict(list)
    for row in rows:
        groups[("全部", "全部")].append(row)
        for field in ("轮次", "问法类型", "来源", "问题标注", "答案标注"):
            if field != "问题标注" or row["问法类型"] == "原问法":
                groups[(field, str(row.get(field) or "（空）"))].append(row)
    fields = ["全部", "轮次", "问法类型", "来源", "问题标注", "答案标注"]
    result = []
    for (field, value), items in sorted(groups.items(), key=lambda pair: (fields.index(pair[0][0]), -len(pair[1]))):
        levels = defaultdict(int)
        for item in items:
            levels[item["等级"]] += 1
        result.append({
            "分组": field, "取值": value, "问法数": len(items),
            "平均要点得分": average(item["要点得分"] for item in items),
            "平均重点覆盖": average(item["重点覆盖"] for item in items),
            "有说错": sum(1 for item in items if item["说错条数"]),
            "与制度不同": sum(1 for item in items if item["与制度不同条数"]),
            "有可疑引用": sum(1 for item in items if item["可疑引用"]),
            "带引用": ratio(item["有引用"] for item in items),
            "检索到依据": ratio(item["检索到依据"] for item in items),
            "引用了依据": ratio(item["引用了依据"] for item in items),
            "行为合适": ratio(item["行为合适"] for item in items),
            "平均用时(秒)": average(item["用时"] for item in items),
            "等级分布": "、".join(f"{level}{count}" for level, count in sorted(levels.items())),
        })
    return result


# ---------- 报告 ----------

DETAIL_COLUMNS = ["编号", "问法类型", "轮次", "来源", "提问", "问题标注", "答案标注", "期望行为", "等级", "要点得分", "重点覆盖",
                  "说错条数", "与制度不同条数", "要点判定", "待确认要点", "行为", "行为合适", "标准答案之外", "疑似错误", "总评", "回答",
                  "有引用", "可疑引用", "检索到依据", "引用了依据", "引用的制度", "检索到的经验", "工具调用", "反问次数", "反问", "用时", "首字用时",
                  "会话链接", "错误"]
WIDTHS = {"提问": 30, "要点判定": 50, "待确认要点": 30, "标准答案之外": 30, "疑似错误": 30, "总评": 30, "回答": 60,
          "引用的制度": 30, "检索到的经验": 24, "反问": 24, "会话链接": 16, "错误": 20}
NOTE = ("说明：要点得分＝(覆盖×1＋部分×0.5)/要点数；重点覆盖＝★要点完全覆盖的比例；等级：说错任一要点为“有错误”，"
        "其次有要点与制度不同（回答引了制度条文、和标准答案说法不同）为“与制度不同”，"
        "得分≥0.8 且重点全覆盖为“好”，≥0.5 为“一般”，其余为“差”；没有计分要点的题为“只观察”。"
        "答案标注为“待核实”的题，判成“说错”也可能是标准答案本身有误，要对照制度原文看。")
GRADE_FILL = {"好": "E2EFDA", "一般": "FFF2CC", "差": "FCE4D6", "有错误": "F8CBAD", "与制度不同": "DDEBF7",
              "失败": "D9D9D9"}


def detail_row(run, record, verdict, metrics):
    result = (verdict or {}).get("结果") or {}
    judged = {item.get("序号"): item for item in result.get("要点", [])}
    marks = "\n".join(f"{judged.get(i, {}).get('判定', '—')}｜{point}"
                      + (f"（{judged[i]['说明']}）" if judged.get(i, {}).get("说明") else "")
                      for i, point in enumerate(run["计分要点"], 1))
    pending = "\n".join(f"{point}：{item.get('回答怎么说', '')}" for point, item in
                        zip(run["待确认要点"], result.get("待确认要点", []) + [{}] * len(run["待确认要点"])))
    titles = list(dict.fromkeys(source["title"] for source in record["来源"] if source["kind"] == "document"))
    # 经验来源的标题是“某同事的经验 · 标签”，按标签认是哪条经验。
    experiences = list(dict.fromkeys(source["title"].removeprefix("某同事的经验 · ")
                                     for source in record["来源"] if source["kind"] == "experience"))
    return {
        **{name: run.get(name, "") for name in ("编号", "问法类型", "轮次", "来源", "提问", "问题标注", "答案标注",
                                                "期望行为")},
        **metrics, "要点判定": marks, "待确认要点": pending, "行为": result.get("行为", ""),
        "行为合适": {"是": True, "否": False}.get(result.get("行为合适")),
        "标准答案之外": result.get("标准答案之外", ""), "疑似错误": result.get("疑似错误", ""),
        "总评": result.get("总评", "") or (verdict or {}).get("错误", ""), "回答": record["回答"],
        "引用的制度": "\n".join(titles), "检索到的经验": "\n".join(experiences),
        "反问": "\n".join(f"{'；'.join(item['问题'])} → {item['代答']}" for item in record["追问"]),
        "用时": record["用时"], "首字用时": record["首字用时"], "会话链接": record["会话链接"], "错误": record["错误"],
    }


def show(value):
    if value is None or isinstance(value, bool):
        return {True: "是", False: "否", None: ""}[value]
    return value


def write_sheet(sheet, columns, rows, widths=None):
    sheet.append(columns)
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="4472C4")
    for row in rows:
        sheet.append([show(row.get(name)) for name in columns])
        for cell in sheet[sheet.max_row]:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
    for index, name in enumerate(columns, 1):
        sheet.column_dimensions[sheet.cell(1, index).column_letter].width = (widths or {}).get(name, 11)
    sheet.freeze_panes = "B2"


def link_cells(sheet, columns, name, label="打开对话"):
    index = columns.index(name) + 1
    for row in range(2, sheet.max_row + 1):
        cell = sheet.cell(row, index)
        if cell.value:
            cell.hyperlink, cell.value, cell.style = cell.value, label, "Hyperlink"


def stability_rows(rows):
    """每个问法一行：各轮等级和得分，看同一问题多跑几次结果稳不稳；同一题的几种问法排在一起，便于对比。"""
    variants = defaultdict(list)
    for row in rows:
        variants[(row["编号"], row["问法类型"])].append(row)
    rounds = max((row["轮次"] for row in rows), default=0)
    result = []
    for (number, kind), items in sorted(variants.items()):
        items.sort(key=lambda item: item["轮次"])
        scores = [item["要点得分"] for item in items if item["要点得分"] is not None]
        grades = [item["等级"] for item in items]
        by_round = {item["轮次"]: item for item in items}
        result.append({
            "编号": number, "问法类型": kind, "提问": items[0]["提问"], "问题标注": items[0]["问题标注"],
            "答案标注": items[0]["答案标注"], "各轮等级": "/".join(grades),
            "平均要点得分": average(scores), "最低": min(scores, default=None), "最高": max(scores, default=None),
            "等级一致": len(set(grades)) == 1, "有说错的轮数": sum(1 for item in items if item["说错条数"]),
            "有可疑引用的轮数": sum(1 for item in items if item["可疑引用"]),
            **{f"第{n}轮对话": by_round[n]["会话链接"] if n in by_round else "" for n in range(1, rounds + 1)},
        })
    return result


def write_report(target, rows, info):
    book = Workbook()
    summary = book.active
    summary.title = "汇总"
    for key, value in info.items():
        summary.append([key, value])
    summary.append([])
    start = summary.max_row + 1
    stats = summarize(rows)
    columns = list(stats[0]) if stats else []
    summary.append(columns)
    for cell in summary[start]:
        cell.font = Font(bold=True)
    for item in stats:
        summary.append([item[name] for name in columns])
    summary.append([])
    summary.append([NOTE])
    summary.column_dimensions["A"].width, summary.column_dimensions["B"].width = 14, 18

    detail = book.create_sheet("明细")
    write_sheet(detail, DETAIL_COLUMNS, rows, WIDTHS)
    grade = DETAIL_COLUMNS.index("等级") + 1
    for row in range(2, detail.max_row + 1):
        color = GRADE_FILL.get(detail.cell(row, grade).value)
        if color:
            detail.cell(row, grade).fill = PatternFill("solid", fgColor=color)
    link_cells(detail, DETAIL_COLUMNS, "会话链接")

    stable = stability_rows(rows)
    if stable:
        sheet = book.create_sheet("稳定性与问法对比")
        columns = list(stable[0])
        write_sheet(sheet, columns, stable, {"提问": 36, "各轮等级": 22})
        for name in columns:
            if name.endswith("轮对话"):
                link_cells(sheet, columns, name, "打开")
    target.parent.mkdir(parents=True, exist_ok=True)
    book.save(target)


# ---------- 主流程 ----------

def read_json(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


async def in_parallel(jobs, workers):
    """最多 workers 个同时进行；内网模型也在服务正式用户，不宜开太多。"""
    limit = asyncio.Semaphore(workers)

    async def guarded(job):
        async with limit:
            await job

    await asyncio.gather(*(guarded(job) for job in jobs))


async def collect_answers(runs, run_dir, client, base_url, workers):
    async def one(position, run, target):
        print(f"[{position}/{len(runs)}] 提问 {run_key(run)}：{run['提问'][:30]}")
        record = await ask(client, base_url, run)
        write_json(target, record)
        print(f"[{position}/{len(runs)}] {run_key(run)} "
              f"{'失败：' + record['错误'] if record['错误'] else '完成'}，{record['用时']} 秒，"
              f"工具 {len(record['工具'])} 次" + (f"，反问 {len(record['追问'])} 次" if record["追问"] else ""))

    jobs = []
    for position, run in enumerate(runs, 1):
        target = run_dir / "answers" / f"{run_key(run)}.json"
        cached = read_json(target)
        if not (cached and not cached["错误"]):
            jobs.append(one(position, run, target))
    await in_parallel(jobs, workers)


async def collect_verdicts(runs, run_dir, agent, rejudge, workers):
    async def one(position, run, record, target):
        print(f"[{position}/{len(runs)}] 判分 {run_key(run)}")
        write_json(target, await judge(agent, run, record))

    jobs = []
    for position, run in enumerate(runs, 1):
        record = read_json(run_dir / "answers" / f"{run_key(run)}.json")
        if record is None or record["错误"] or not record["回答"]:
            continue
        target = run_dir / "judge" / f"{run_key(run)}.json"
        cached = read_json(target)
        if cached and not cached["错误"] and cached["版本"] == judge_fingerprint(run, record) and not rejudge:
            continue
        jobs.append(one(position, run, record, target))
    await in_parallel(jobs, workers)


def build_report(plan, run_dir, name, source):
    rows, first = [], None
    for run in sorted((run for order in plan for run in order),
                      key=lambda run: (run["编号"], run["问法类型"], run["轮次"])):
        record = read_json(run_dir / "answers" / f"{run_key(run)}.json")
        if record is None:
            continue
        first = first or record
        verdict = read_json(run_dir / "judge" / f"{run_key(run)}.json")
        rows.append(detail_row(run, record, verdict, score(run, record, verdict)))
    info = {"测评名称": name, "测评集": source.name, "生成时间": datetime.now().isoformat(timespec="seconds"),
            "被测模型": (first or {}).get("模型", ""), "提示词版本": (first or {}).get("提示词版本", ""),
            "索引版本": (first or {}).get("索引版本", ""), "轮数": len(plan),
            "问法数": len(plan[0]) if plan else 0, "回答数": len(rows)}
    target = run_dir / f"测评报告-{name}.xlsx"
    write_report(target, rows, info)
    return target, rows


async def main(argv=None, transport=None):
    parser = argparse.ArgumentParser(description="办事助手自动测评")
    parser.add_argument("cases", type=Path, help="测评集 Excel（含“测评集”页）")
    parser.add_argument("--user", required=True, help="测评账号（建议单独的普通员工账号）")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000", help="办事助手地址")
    parser.add_argument("--ca", type=Path, help="办事助手用自签名 HTTPS 时的证书文件")
    parser.add_argument("--run", default=f"{datetime.now():%Y%m%d-%H%M}", help="测评名称；同名重跑只补没做完的题")
    parser.add_argument("--only", help="只测这些编号，逗号分隔，如 C01,F13")
    parser.add_argument("--no-judge", action="store_true", help="只提问、不判分")
    parser.add_argument("--rejudge", action="store_true", help="不提问，全部重新判分")
    parser.add_argument("--rounds", type=int, default=4, help="跑几轮，默认 4：每轮把全部问法跑一遍，每轮打乱顺序")
    parser.add_argument("--seed", help="打乱顺序用的随机种子，默认用测评名称（同名重跑顺序不变）")
    parser.add_argument("--workers", type=int, default=3, help="同时提问/判分的路数，默认 3")
    parser.add_argument("--judge-effort", help="裁判思考强度（院内 vLLM：off/low/high/xhigh），默认用 .env 的设置")
    args = parser.parse_args(argv)

    runs = load_cases(args.cases)
    if args.only:
        wanted = {item.strip() for item in args.only.split(",")}
        runs = [run for run in runs if run["编号"] in wanted]
    run_dir = RUNS_DIR / args.run
    base_url = args.base_url.rstrip("/")
    plan = schedule(runs, args.rounds, args.seed or args.run)
    print(f"测评集 {args.cases.name}：{len(runs)} 个问法 × {args.rounds} 轮，结果目录 {run_dir}")

    if not args.rejudge:
        password = os.environ.get("EVAL_PASSWORD") or getpass.getpass(f"{args.user} 的密码：")
        async with httpx2.AsyncClient(base_url=base_url, transport=transport, trust_env=False,
                                      verify=str(args.ca) if args.ca else True,
                                      timeout=httpx2.Timeout(600, connect=10)) as client:
            await login(client, args.user, password)
            for number, order in enumerate(plan, 1):
                print(f"\n第 {number}/{len(plan)} 轮")
                await collect_answers(order, run_dir, client, base_url, args.workers)
    if not args.no_judge:
        await collect_verdicts([run for order in plan for run in order], run_dir,
                               create_judge(Settings.load(), args.judge_effort), args.rejudge, args.workers)
    target, rows = build_report(plan, run_dir, args.run, args.cases)
    failed = sum(1 for row in rows if row["等级"] == "失败")
    print(f"\n报告：{target}\n共 {len(rows)} 个回答" + (f"，{failed} 个失败（同名重跑只补这些）" if failed else ""))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
