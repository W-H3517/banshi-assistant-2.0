import asyncio
import json
import logging
from contextlib import suppress
from copy import deepcopy
from dataclasses import replace

from fastapi import HTTPException
from pydantic_ai import DeferredToolRequests, DeferredToolResults
from pydantic_ai.capabilities import Instrumentation
from pydantic_ai.messages import (
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    PartDeltaEvent,
    PartStartEvent,
    RetryFeedbackPart,
    TextPart,
    TextPartDelta,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.usage import RunUsage, UsageLimits
from sqlalchemy import select, update

from .agent import create_agent, opening_search, prompt_version
from .db import Conversation, now
from .indexing import INDEX_VERSION
from .knowledge.pages import without_page_images

logger = logging.getLogger(__name__)


def saved_history(messages, keep_thinking):
    """要写进数据库的对话历史。思考内容始终不展示给用户。

    院内 vLLM（Qwen4 preserve_thinking）要求历史思考随后续请求回传，所以连同思考一起保存；
    其他供应商的思考只在本次运行内使用，不写进历史。看原页的页面图只在当轮使用，换成文字说明再保存。"""
    if not keep_thinking:
        messages = [replace(message, parts=[part for part in message.parts if not isinstance(part, ThinkingPart)])
                    if isinstance(message, ModelResponse) else message for message in messages]
    messages = [replace(message, parts=[
        replace(part, content=without_page_images(part.content))
        if isinstance(part, ToolReturnPart) and part.tool_name == "read_page" else part
        for part in message.parts]) if isinstance(message, ModelRequest) else message for message in messages]
    return ModelMessagesTypeAdapter.dump_python(messages, mode="json")


async def owned(db, conversation_id, user_id):
    async with db.sessions() as session:
        conversation = await session.scalar(select(Conversation).where(
            Conversation.id == conversation_id, Conversation.user_id == user_id,
        ))
    if conversation is None:
        raise HTTPException(404, "会话不存在")
    return conversation


def detail(conversation):
    return {key: getattr(conversation, key) for key in (
        "id", "title", "updated_at", "status", "transcript", "pending", "error", "archived",
    )}


SHOWN_ARGS = {"search_documents": ("queries",), "locate_document_structure": ("query",),
              "query_table": ("keywords", "columns"), "ask_question": ("question",),
              "read_page": ("pages",)}


def tool_input(name, args):
    """界面“检索过程”显示的工具输入：只保留能说明查了什么的参数。"""
    return {key: args[key] for key in SHOWN_ARGS.get(name, ()) if args.get(key) not in (None, "")}


def tool_summary(name, content):
    """界面“检索过程”显示的工具结果摘要，不含正文。"""
    if name == "search_documents":
        return {key: len(content[key]) for key in ("items", "documents", "experiences")}
    if name == "locate_document_structure":
        return {"total": content["total"]}
    if name == "query_table":
        return {"rows": len(content["rows"])}
    if name == "read_page":
        info = content[0]
        return {"title": info["title"], "pages": [page["page"] for page in info["pages"]],
                "images": sum(page["mode"] == "image" for page in info["pages"])}
    return {"answer": content}  # 追问恢复时工具结果就是用户的回答


class ChatService:
    def __init__(self, db, settings, agent_factory=create_agent, instrumentation=None):
        self.db, self.settings, self.agent_factory = db, settings, agent_factory
        self.tasks = {}
        self.instrumentation = instrumentation
        self.lifecycle_lock = asyncio.Lock()

    async def reserve(self, user, conversation_id, prompt, answers, images=()):
        # 新事务内先条件更新，再读历史与校验；异常自动回滚占用状态。
        async with self.db.sessions.begin() as session:
            reserved = await session.execute(update(Conversation).where(
                Conversation.id == conversation_id, Conversation.user_id == user.id,
                Conversation.status.in_(["idle", "waiting", "failed", "interrupted"]),
            ).values(status="running", error="", archived=False))  # 在归档的对话里继续提问即取消归档
            if reserved.rowcount != 1:
                exists = await session.scalar(select(Conversation.id).where(
                    Conversation.id == conversation_id, Conversation.user_id == user.id,
                ))
                if exists is None:
                    raise HTTPException(404, "会话不存在")
                raise HTTPException(409, "当前会话正在生成")
            conversation = await session.get(Conversation, conversation_id)
            task = self.tasks.get(conversation_id)
            if task is not None and not task.done():
                raise HTTPException(409, "上一轮正在收尾，请稍后重试")
            if conversation.model != self.settings.conversation_model:
                raise HTTPException(409, "会话模型与配置不同，请新建会话")
            if conversation.pending:
                if prompt or images or set(answers) != {item["id"] for item in conversation.pending}:
                    raise HTTPException(422, "请回答当前全部问题后继续")
                if not all(answer.strip() for answer in answers.values()):
                    raise HTTPException(422, "回答不能为空")
            elif not (prompt.strip() or images) or answers:
                raise HTTPException(422, "请输入消息；当前没有待回答的工具问题")
            if images and not self.settings.image_input:
                raise HTTPException(422, "当前模型不支持图片提问")
            if not self.settings.model_ready:
                raise HTTPException(503, "模型密钥尚未配置，资料库仍可使用")
        return conversation

    async def start(self, user, conversation_id, prompt, answers, images=()):
        # 请求断开不能把已提交的占用遗留在任务登记之前。
        startup = asyncio.create_task(self.launch(user, conversation_id, prompt, answers, list(images)))
        try:
            task, queue = await asyncio.shield(startup)
        except asyncio.CancelledError:
            with suppress(Exception):
                task, queue = await startup
                await self.cancel(task)
            raise
        return self.stream(task, queue)

    async def launch(self, user, conversation_id, prompt, answers, images):
        # 只串行化启动/停止的短过程，不在模型和工具运行期间持锁。
        async with self.lifecycle_lock:
            conversation = await self.reserve(user, conversation_id, prompt, answers, images)
            queue = asyncio.Queue()
            started = asyncio.Event()
            coroutine = self.run(user, conversation, prompt, answers, images, queue, started)
            try:
                task = asyncio.create_task(coroutine)
            except Exception:
                coroutine.close()
                await self.fail(conversation, "生成任务启动失败，请重试。", "failed")
                raise
            self.tasks[conversation_id] = task
            task.add_done_callback(lambda finished: self.forget(conversation_id, finished))
            # 确保任务进入异常清理范围，才允许 stop 取消它。
            await started.wait()
            return task, queue

    def forget(self, conversation_id, task):
        if self.tasks.get(conversation_id) is task:
            self.tasks.pop(conversation_id)

    async def cancel(self, task):
        if not task.done() and not task.cancelling():
            task.cancel()
        with suppress(asyncio.CancelledError):
            await asyncio.shield(task)

    async def stream(self, task, queue):
        try:
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=15)
                except TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                if item is None:
                    break
                yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n"
        finally:
            await self.cancel(task)

    async def run(self, user, conversation, prompt, answers, images, queue, started):
        try:
            started.set()
            await self.generate(user, conversation, prompt, answers, images, queue)
        except asyncio.CancelledError:
            await self.fail(conversation, "已停止生成，未完成内容未写入历史。", "interrupted")
            queue.put_nowait({"type": "error", "message": "已停止生成"})
        except Exception as exc:  # noqa: BLE001 -- SSE 边界不回显敏感异常正文。
            logger.error("conversation=%s failed type=%s", conversation.id, type(exc).__name__)
            # 员工看不懂异常类名；类名只记日志，界面告诉员工能做什么。
            message = "这次没能生成可靠的回答，问题已放回输入框，请重新发送或换个问法。"
            await self.fail(conversation, message, "failed")
            queue.put_nowait({"type": "error", "message": message})
        finally:
            queue.put_nowait(None)

    async def generate(self, user, conversation, prompt, answers, images, queue):
        transcript = deepcopy(conversation.transcript)
        # 生成时的模型、提示词和索引版本记在回答上，反馈时据此复现；上线前的旧回答没有这三项。
        assistant = {"role": "assistant", "text": "", "tools": [], "sources": [],
                     "model": self.settings.conversation_model,
                     "prompt_version": prompt_version(self.settings), "index_version": INDEX_VERSION}
        if answers:
            for message in transcript:
                for tool in message.get("tools", []):
                    if tool["id"] in answers:
                        tool["status"] = "done"
            answer_text = "\n".join(
                f"{item['question']}：{answers[item['id']]}" for item in conversation.pending
            )
            transcript.append({"role": "user", "text": answer_text})
        elif images:
            # 界面按 identifier 从历史里取回图片显示，transcript 不存图片数据。
            transcript.append({"role": "user", "text": prompt, "images": [image.identifier for image in images]})
        else:
            transcript.append({"role": "user", "text": prompt})

        def cite(doc_id, page, title, node_id):
            """记录一处制度来源：同一文件同一页只列一条，nodes 累计本轮在该页检索或读取过的段落。"""
            source = next((s for s in assistant["sources"] if s["kind"] == "document"
                           and s["id"] == doc_id and s["page"] == page), None)
            if source is None:
                source = {"id": doc_id, "page": page, "kind": "document", "title": title, "nodes": []}
                assistant["sources"].append(source)
            elif node_id is None or node_id in source["nodes"]:
                return
            if node_id:
                source["nodes"].append(node_id)
            queue.put_nowait({"type": "source", **source, "nodes": [*source["nodes"]]})

        note = ""  # 本次模型响应里调用工具前说的话，等工具调用事件到达后挂到那一步上

        async def events(ctx, stream):
            nonlocal note
            if any(isinstance(part, RetryFeedbackPart) for part in ctx.messages[-1].parts):
                # 上一段回答被输出校验退回：撤下已推给前端的正文，等重新生成。
                assistant["text"] = ""
                queue.put_nowait({"type": "note", "text": note})
            async for event in stream:
                text = None
                if isinstance(event, PartStartEvent) and isinstance(event.part, ToolCallPart):
                    if assistant["text"]:
                        # 模型一开始调用工具，前面的话就是处理过程：立即移出正文，
                        # 不等整段参数生成完，减少用户把它当成回答的时间。
                        note, assistant["text"] = note + assistant["text"], ""
                        queue.put_nowait({"type": "note", "text": note})
                elif isinstance(event, PartStartEvent) and isinstance(event.part, TextPart):
                    # 同一段文字里先后开始的文字块之间空一行。
                    text = ("\n\n" if assistant["text"] else "") + event.part.content
                elif isinstance(event, PartDeltaEvent) and isinstance(event.delta, TextPartDelta):
                    text = event.delta.content_delta
                elif isinstance(event, FunctionToolCallEvent):
                    name = event.part.tool_name
                    tool = {"id": event.tool_call_id, "name": name, "status": "running",
                            "input": tool_input(name, event.part.args_as_dict())}
                    if note:
                        # 调用工具前说的话属于处理过程，挂在这一步上；正文只留最后的回答。
                        tool["note"], note = note, ""
                    assistant["tools"].append(tool)
                    queue.put_nowait({"type": "tool", **tool})
                elif isinstance(event, FunctionToolResultEvent):
                    succeeded = isinstance(event.part, ToolReturnPart) and event.part.outcome == "success"
                    for tool in assistant["tools"]:
                        if tool["id"] == event.tool_call_id:
                            tool["status"] = "done"
                            if succeeded:
                                tool["result"] = tool_summary(tool["name"], event.part.content)
                            queue.put_nowait({"type": "tool", **tool})
                    if succeeded and event.part.tool_name == "search_documents":
                        content = event.part.content
                        for item in content["experiences"]:
                            source = {"id": item["id"], "kind": "experience",
                                      "title": "某同事的经验 · " + "、".join(item["tags"])}
                            if source not in assistant["sources"]:
                                assistant["sources"].append(source)
                                queue.put_nowait({"type": "source", **source})
                        titles = content["documents"]
                        rules = [rule for card in content.get("rule_cards", []) for rule in card["rules"]]
                        for form in content.get("forms", []):
                            for page in form["pages"]:
                                cite(form["id"], page, form["title"], None)
                        for doc in content["items"] + rules:
                            for page in doc.get("pages", [doc.get("page")]):
                                cite(doc["id"], page, doc.get("title") or titles[doc["id"]],
                                     doc.get("node_id"))
                    if succeeded and event.part.tool_name == "read_page":
                        info = event.part.content[0]
                        for page in info["pages"]:
                            cite(info["id"], page["page"], info["title"], None)
                    if succeeded and event.part.tool_name == "query_table":
                        content = event.part.content
                        for row in content["rows"]:
                            cite(content["id"], row["page"], content["title"], row["node_id"])
                if text:
                    assistant["text"] += text
                    queue.put_nowait({"type": "delta", "text": text})

        agent = self.agent_factory(self.settings, user.id, self.db)
        usage = RunUsage(requests=conversation.requests if answers else 0)
        history = ModelMessagesTypeAdapter.validate_python(conversation.history)
        # 带图片时用户消息是“文字 + 图片”的多模态内容，按 OpenAI 格式以 base64 data URI 发送。
        content = [prompt or "请根据图片回答。", *images] if images else prompt
        # 开场检索开启时，历史以待执行的检索调用结尾，运行先执行它再请求模型；只有图片没有文字时不做开场检索。
        if answers:
            user_prompt, messages = None, history
        elif self.settings.opening_search and prompt.strip():
            user_prompt, messages = None, [*history, *opening_search(prompt, content)]
        else:
            user_prompt, messages = content, history
        result = await agent.run(
            user_prompt, message_history=messages,
            deferred_tool_results=DeferredToolResults(calls=answers) if answers else None,
            event_stream_handler=events, usage=usage, usage_limits=UsageLimits(),
            conversation_id=conversation.id,
            metadata={"conversation_id": conversation.id, "user_id": user.id},
            capabilities=[Instrumentation(settings=self.instrumentation)]
            if self.instrumentation else [],
        )
        pending = []
        if isinstance(result.output, DeferredToolRequests):
            pending = [{"id": call.tool_call_id, **call.args_as_dict()}
                       for call in result.output.calls]
            for tool in assistant["tools"]:
                if tool["name"] == "ask_question":
                    tool["status"] = "waiting"
        elif not assistant["text"]:
            assistant["text"] = result.output
        transcript.append(assistant)
        await self.save(conversation.id, {
            "history": saved_history(result.all_messages(), self.settings.keeps_thinking),
            "transcript": transcript,
            "pending": pending, "status": "waiting" if pending else "idle", "error": "",
            "requests": usage.requests if pending else 0, "updated_at": now(),
            "title": (prompt[:30] or "图片提问") if conversation.title == "新对话" else conversation.title,
        })
        queue.put_nowait({"type": "done"})
        logger.info("conversation=%s completed requests=%s", conversation.id, usage.requests)

    async def save(self, conversation_id, values):
        # 成功、失败和停止均完整落盘；后来的取消不能打断收尾事务。
        saving = asyncio.create_task(self.write_result(conversation_id, values))
        try:
            await asyncio.shield(saving)
        except asyncio.CancelledError:
            await saving

    async def write_result(self, conversation_id, values):
        async with self.db.sessions.begin() as session:
            await session.execute(update(Conversation).where(
                Conversation.id == conversation_id,
            ).values(**values))

    async def fail(self, conversation, message, status):
        await self.save(conversation.id, {
            "status": "waiting" if conversation.pending else status, "error": message,
        })

    async def stop(self, conversation_id):
        async with self.lifecycle_lock:
            task = self.tasks.get(conversation_id)
        if task:
            await self.cancel(task)

    async def close(self):
        for conversation_id in list(self.tasks):
            await self.stop(conversation_id)
