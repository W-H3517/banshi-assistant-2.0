"""自动测评脚本：用模拟模型跑一遍“提问 → 反问代答 → 裁判 → 报告”，不连真实模型。"""

import asyncio
import json
from itertools import pairwise

import httpx2
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.deepseek import DeepSeekProvider

from backend import agent as agent_module
from backend.agent import create_agent
from backend.app import create_app
from backend.config import Settings
from scripts import run_eval
from tests.test_app import TEST_PASSWORD, ensure_user, sse, tool

HEADER = ["编号", "来源", "问题", "补全问法", "计分要点", "待确认要点", "依据", "期望行为", "问题标注", "答案标注",
          "追问时的回答", "是否测评", "备注"]


def make_cases(path):
    book = Workbook()
    sheet = book.active
    sheet.title = "测评集"
    sheet.append(HEADER)
    sheet.append(["C01", "常见问题", "培训报销？", "外地培训报销要准备什么材料？", "★培训通知\n发票", "报销时限",
                  "", "直接作答", "表述宽泛", "不全", "外地", "是", ""])
    sheet.append(["C02", "常见问题", "不测这题", "", "", "", "", "", "清晰", "无答案", "", "否", ""])
    book.save(path)


class Bridge(httpx2.AsyncBaseTransport):
    """把脚本的异步请求转给 TestClient（它负责应用的启动和 Cookie）。"""

    def __init__(self, client):
        self.client = client

    async def handle_async_request(self, request):
        response = await asyncio.to_thread(
            self.client.request, request.method, request.url.raw_path.decode(),
            content=request.read(), headers={"content-type": request.headers.get("content-type", "")})
        # TestClient 已解压正文，去掉压缩相关的头。
        headers = {key: value for key, value in response.headers.items()
                   if key not in ("content-encoding", "content-length")}
        return httpx2.Response(response.status_code, headers=headers, content=response.content)


def test_load_cases_expands_variants_and_skips(tmp_path):
    make_cases(tmp_path / "cases.xlsx")
    runs = run_eval.load_cases(tmp_path / "cases.xlsx")
    assert [(run["编号"], run["问法类型"], run["提问"]) for run in runs] == [
        ("C01", "原问法", "培训报销？"), ("C01", "补全问法", "外地培训报销要准备什么材料？")]
    assert runs[0]["计分要点"] == ["★培训通知", "发票"] and runs[0]["待确认要点"] == ["报销时限"]


def test_score_grades_and_basis_hit():
    run = {"计分要点": ["★培训通知", "发票"], "依据": "《中国工业互联网研究院培训费管理办法》"}
    record = {"回答": "见[培训费管理办法，第 2 页](/api/documents/d1#page=2)", "错误": "", "工具": [], "追问": [],
              "来源": [{"id": "d1", "kind": "document", "title": "培训费管理办法.pdf", "page": 2}]}
    verdict = lambda *marks: {"结果": {"要点": [{"序号": i, "判定": m} for i, m in enumerate(marks, 1)]}}
    good = run_eval.score(run, record, verdict("覆盖", "部分"))
    assert (good["要点得分"], good["重点覆盖"], good["等级"]) == (0.75, 1.0, "一般")
    assert good["检索到依据"] and good["引用了依据"] and good["有引用"]
    assert run_eval.score(run, record, verdict("覆盖", "覆盖"))["等级"] == "好"
    assert run_eval.score(run, record, verdict("说错", "覆盖"))["等级"] == "有错误"
    assert run_eval.score(run, {**record, "错误": "超时"}, None)["等级"] == "失败"
    assert run_eval.score({**run, "计分要点": []}, record, verdict())["等级"] == "只观察"


def test_end_to_end_asks_follows_up_judges_and_reports(tmp_path, monkeypatch):
    make_cases(tmp_path / "cases.xlsx")
    calls = {}

    def handler(request):
        # 原问法先反问再作答；补全问法直接作答。
        body = json.loads(request.content)
        last = body["messages"][-1]
        asked = any(message.get("tool_calls") and message["tool_calls"][0]["function"]["name"] == "ask_question"
                    for message in body["messages"])
        first_question = next(m["content"] for m in body["messages"] if m["role"] == "user")
        calls[first_question] = calls.get(first_question, 0) + 1
        if first_question == "培训报销？" and not asked:
            return tool("ask_question", {"question": "是外地培训吗？"}, "ask1")
        assert last["role"] == "tool"
        return sse({"role": "assistant", "content": "请准备培训通知和发票。[培训办法，第 1 页](/api/documents/x#page=1)"})

    def factory(settings, user_id, db):
        client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
        model = OpenAIChatModel(settings.model, provider=DeepSeekProvider(api_key="test-key", http_client=client))
        return create_agent(settings, user_id, db, model=model)

    prompts = []

    def judge_model(messages, info):
        prompts.append(messages[-1].parts[-1].content)
        return ModelResponse(parts=[TextPart(json.dumps({
            "要点": [{"序号": 1, "判定": "覆盖"}, {"序号": 2, "判定": "覆盖"}],
            "待确认要点": [{"序号": 1, "回答怎么说": "未提及"}], "行为": "直接作答", "行为合适": "是",
            "标准答案之外": "", "疑似错误": "", "总评": "好"}, ensure_ascii=False))])

    monkeypatch.setattr(run_eval, "RUNS_DIR", tmp_path / "runs")
    # 测试库里没有文件：把回答链接的文件 x 当作已检索到，免得被引用校验退回。
    monkeypatch.setattr(agent_module, "known_documents", lambda messages: {"x"})
    monkeypatch.setattr(run_eval, "create_judge", lambda settings, effort: Agent(FunctionModel(judge_model)))
    monkeypatch.setenv("EVAL_PASSWORD", TEST_PASSWORD)
    settings = Settings(data_dir=tmp_path, api_key="test-key", opening_search=True)
    with TestClient(create_app(settings, agent_factory=factory)) as client:
        ensure_user(client, "alice")
        argv = [str(tmp_path / "cases.xlsx"), "--user", "alice", "--base-url", "http://testserver", "--run", "t1",
                "--rounds", "2"]
        assert asyncio.run(run_eval.main(argv, transport=Bridge(client))) == 0
        run_dir = tmp_path / "runs/t1"
        original = json.loads((run_dir / "answers/C01-原问法-第1轮.json").read_text(encoding="utf-8"))
        assert original["追问"] == [{"问题": ["是外地培训吗？"], "代答": "外地"}]
        assert original["回答"].startswith("请准备培训通知和发票")
        assert original["会话链接"] == f"http://testserver/#/chat/{original['会话']}"
        assert client.get(f"/api/conversations/{original['会话']}").json()["status"] == "idle"
        # 裁判看到的回答去掉了链接地址，也看到了代答经过。
        asked = next(prompt for prompt in prompts if prompt.startswith("员工问题：培训报销？"))
        assert "/api/documents" not in asked and "测评代答：外地" in asked

        # 同名重跑：回答和判分都用缓存，不再请求模型。
        before = dict(calls)
        asyncio.run(run_eval.main(argv, transport=Bridge(client)))
        assert calls == before and len(prompts) == 4

    book = load_workbook(run_dir / "测评报告-t1.xlsx")
    assert book.sheetnames == ["汇总", "明细", "稳定性与问法对比"]
    detail = list(book["明细"].iter_rows(values_only=True))
    columns = detail[0]
    assert [(row[columns.index("问法类型")], row[columns.index("轮次")], row[columns.index("等级")])
            for row in detail[1:]] == [("原问法", 1, "好"), ("原问法", 2, "好"), ("补全问法", 1, "好"), ("补全问法", 2, "好")]
    stable = list(book["稳定性与问法对比"].iter_rows(values_only=True))
    assert [row[stable[0].index("各轮等级")] for row in stable[1:]] == ["好/好", "好/好"]
    assert detail[1][columns.index("会话链接")] == "打开对话"
    assert book["明细"].cell(2, columns.index("会话链接") + 1).hyperlink.target == original["会话链接"]


def test_in_parallel_caps_workers():
    state = {"now": 0, "peak": 0, "done": 0}

    async def job():
        state["now"] += 1
        state["peak"] = max(state["peak"], state["now"])
        await asyncio.sleep(0.01)
        state["now"] -= 1
        state["done"] += 1

    asyncio.run(run_eval.in_parallel([job() for _ in range(7)], 3))
    assert (state["peak"], state["done"]) == (3, 7)


def test_title_match_citation_check_and_policy_difference():
    assert run_eval.same_title(
        run_eval.normalize_title("关于进一步规范院中层领导及工作人员参与外部科研学术工作的通知"),
        "发文-关于进一步规范院中层领导人员及各部门工作人员参与外部科研学术工作的通知")
    assert not run_eval.same_title(run_eval.normalize_title("差旅费管理办法"), "会议费管理办法（修订）")
    record = {"回答": "见[甲](/api/documents/aa11#page=1)和[乙](/api/documents/bb22#page=3)", "错误": "",
              "工具": [], "追问": [], "来源": [{"id": "aa11", "kind": "document", "title": "甲", "page": 1}]}
    assert run_eval.suspicious_citations(record) == ["bb22"]
    run = {"计分要点": ["★会前一周周三", "特殊情况周五上午"]}
    verdict = {"结果": {"要点": [{"序号": 1, "判定": "与制度不同"}, {"序号": 2, "判定": "未覆盖"}]}}
    row = run_eval.score(run, record, verdict)
    assert (row["等级"], row["与制度不同条数"], row["说错条数"], row["可疑引用"]) == ("与制度不同", 1, 0, 1)
    # 明细里列出检索到的经验，按标签认是哪条，用于录入经验前后对比。
    record = {**record, "用时": 10, "首字用时": 1, "会话链接": "", "来源": [
        *record["来源"], {"id": "e1", "kind": "experience", "title": "某同事的经验 · 上会、议题", "page": None}]}
    detail = run_eval.detail_row({**run, "编号": "F30", "待确认要点": []}, record, verdict, row)
    assert (detail["引用的制度"], detail["检索到的经验"]) == ("甲", "上会、议题")


def test_summary_order_and_question_tags_count_original_wording_only():
    def row(kind, tag, points):
        return {"问法类型": kind, "轮次": 1, "来源": "常见问题", "问题标注": tag, "答案标注": "完整", "要点得分": points,
                "重点覆盖": None, "说错条数": 0, "与制度不同条数": 0, "可疑引用": 0, "有引用": True,
                "检索到依据": None, "引用了依据": None, "行为合适": True, "用时": 10, "等级": "一般"}
    stats = run_eval.summarize([row("原问法", "表述宽泛", 0.2), row("补全问法", "表述宽泛", 1.0),
                                row("原问法", "清晰", 0.8)])
    assert [item["分组"] for item in stats] == ["全部", "轮次", "问法类型", "问法类型", "来源", "问题标注", "问题标注", "答案标注"]
    vague = next(item for item in stats if item["取值"] == "表述宽泛")
    assert (vague["问法数"], vague["平均要点得分"]) == (1, 0.2)


def test_multiline_variants_and_shuffled_rounds(tmp_path):
    book = Workbook()
    sheet = book.active
    sheet.title = "测评集"
    sheet.append(["编号", "问题", "补全问法"])
    for number in range(1, 6):
        sheet.append([f"C0{number}", f"问题{number}", f"补全{number}a\n补全{number}b" if number % 2 else ""])
    book.save(tmp_path / "cases.xlsx")
    runs = run_eval.load_cases(tmp_path / "cases.xlsx")
    assert [run["问法类型"] for run in runs if run["编号"] == "C01"] == ["原问法", "补全问法", "补全问法2"]
    plan = run_eval.schedule(runs, 4, "seed")
    assert len(plan) == 4 and all(sorted(map(run_eval.run_key, order)) == sorted(
        run_eval.run_key({**run, "轮次": number}) for run in runs) for number, order in enumerate(plan, 1))
    flat = [run for order in plan for run in order]
    assert all(a["编号"] != b["编号"] for a, b in pairwise(flat))
    assert [run["提问"] for run in plan[0]] != [run["提问"] for run in plan[1]]
    assert run_eval.schedule(runs, 4, "seed") == plan
