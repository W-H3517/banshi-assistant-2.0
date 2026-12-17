<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ArrowDown, ArrowRight, ChatDotRound, Close, CopyDocument, List, Picture, WarningFilled } from '@element-plus/icons-vue'
import { ElMessage } from 'element-plus'
import { api, isAbortError, type Message, type Source, type Tool } from '../api'
import type { Rating } from '../answerFeedback'
import { compressImage, imageSrc, MAX_SOURCE_BYTES } from '../chatImages'
import AnswerRating from '../components/AnswerRating.vue'
import EvidencePanel, { type Evidence } from '../components/EvidencePanel.vue'
import ExperienceDraftCard from '../components/ExperienceDraftCard.vue'
import Markdown from '../components/Markdown.vue'
import { sourceKey, useChatSession } from '../composables/useChatSession'
import type { OwnExperience } from '../experience'
import { parseExperienceDrafts } from '../experienceDraft'
import { guard, showError } from '../feedback'
import { useAuthStore } from '../stores/auth'
import { MAX_PARALLEL, useChatStore } from '../stores/chat'
import { useExperienceStore } from '../stores/experiences'
import { useLibraryStore } from '../stores/library'

/** 每条回答下方的固定提示：只在界面显示，不经模型、不存聊天记录，复制回答时不带上。 */
const ANSWER_NOTICE = '系统试运行中，解析或有误差，关键信息请核对原文或咨询同事。银行账户、收款信息等，使用前务必与原文逐字核对。回答仅供参考，以正式制度和主管部门解释为准。'

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const chat = useChatStore()
const library = useLibraryStore()
const experiences = useExperienceStore()
const { scrollArea, following, onScroll, scrollDown, jumpToLatest, send } = useChatSession()
/** 右侧证据栏当前显示的制度片段或经验。 */
const evidence = ref<Evidence | null>(null)
/** 输入框随内容增高，超过 COMPOSER_MAX_LINES 行后才在框内滚动。 */
const composerInput = ref<HTMLTextAreaElement>()
const COMPOSER_MAX_LINES = 8
function fitComposer() {
  const el = composerInput.value
  if (!el) return
  el.style.height = 'auto'
  const max = parseFloat(getComputedStyle(el).lineHeight) * COMPOSER_MAX_LINES
  el.style.height = `${Math.min(el.scrollHeight, max)}px`
  el.style.overflowY = el.scrollHeight > max ? 'auto' : 'hidden'
}
watch(() => chat.draft, fitComposer, { flush: 'post' })
onMounted(fitComposer)

// 模型思考时界面没有别的变化，显示已等的秒数，免得以为卡住了。只计本页发起的一轮（刷新后接着看的没有开始时间）。
const now = ref(Date.now())
const clock = window.setInterval(() => { now.value = Date.now() }, 1000)
onUnmounted(() => window.clearInterval(clock))
const waited = computed(() => {
  const start = chat.current && chat.startedAt[chat.current.id]
  return start ? `${Math.max(0, Math.floor((now.value - start) / 1000))} 秒` : ''
})

/** 输入框能否编辑：生成中、等待回答追问或模型未配置时不能。 */
const composerLocked = () => chat.busy || Boolean(chat.current?.pending.length) || !auth.modelReady
/** 图片提问：选择或粘贴的图片先在浏览器里压缩，发送时随问题一起上传。 */
const imageInput = ref<HTMLInputElement>()
const compressing = ref(0)
async function addImages(files: File[]) {
  const images = files.filter(file => file.type.startsWith('image/'))
  if (!images.length) return
  const room = auth.maxImages - chat.draftImages.length - compressing.value
  if (images.length > room) ElMessage.warning(`一次最多附带 ${auth.maxImages} 张图片`)
  for (const file of images.slice(0, Math.max(room, 0))) {
    if (file.size > MAX_SOURCE_BYTES) { ElMessage.warning(`${file.name} 超过 30MB，请截取需要的部分后再上传`); continue }
    compressing.value++
    try { chat.draftImages.push(await compressImage(file)) }
    catch { ElMessage.warning(`${file.name} 无法识别为图片`) }
    finally { compressing.value-- }
  }
}
function pickImages(event: Event) {
  const input = event.target as HTMLInputElement
  void addImages([...input.files || []])
  input.value = ''
}
function pasteImages(event: ClipboardEvent) {
  if (!auth.imageInput) return
  const files = [...event.clipboardData?.files || []].filter(file => file.type.startsWith('image/'))
  if (!files.length) return
  event.preventDefault()
  void addImages(files)
}
const canSend = () => Boolean(chat.draft.trim() || chat.draftImages.length) && !compressing.value && !composerLocked()

const statusLabel: Record<string, string> = { waiting: '等待你的回答', failed: '生成失败', interrupted: '已中断' }
const toolLabel: Record<string, string> = {
  search_documents: '搜索正文', locate_document_structure: '定位制度', query_table: '查表格', read_document_content: '读取内容', read_page: '看原页', ask_question: '询问用户',
}
const scopeLabel: Record<string, string> = { node: '所选段落', article: '整条条款', neighbors: '相邻段落', page: '原页核对' }
/** 新对话页的推荐问题：由高级管理员设置，为空时不显示。 */
const examples = ref<string[]>([])
const MAX_EXAMPLES = 8
const editingExamples = ref(false)
const examplesDraft = ref('')
const savingExamples = ref(false)
onMounted(() => guard(async () => { examples.value = (await api<{ questions: string[] }>('/example-questions')).questions }))
function editExamples() {
  examplesDraft.value = examples.value.join('\n')
  editingExamples.value = true
}
async function saveExamples() {
  const questions = examplesDraft.value.split('\n').map(q => q.trim()).filter(Boolean)
  if (questions.length > MAX_EXAMPLES) { ElMessage.warning(`最多 ${MAX_EXAMPLES} 条`); return }
  savingExamples.value = true
  try {
    examples.value = (await api<{ questions: string[] }>('/example-questions', {
      method: 'PUT', body: JSON.stringify({ questions }),
    })).questions
    editingExamples.value = false
    ElMessage.success(questions.length ? '已保存' : '已保存，新对话页不再显示推荐问题')
  } catch (error) { showError(error) } finally { savingExamples.value = false }
}

const available = (source: Source) =>
  (source.kind === 'experience' ? experiences.availableIds : library.availableIds).includes(source.id)
const shown = (source: Source) => evidence.value?.kind === source.kind && evidence.value.id === source.id
  && (source.kind === 'experience' || (evidence.value as { page: number }).page === source.page)

/** 检索过程的标题：进行中显示当前步骤，结束后汇总查阅了多少资料。 */
function processTitle(message: Message) {
  const tools = message.tools || []
  const running = tools.find(tool => tool.status === 'running')
  if (running) return `正在${toolLabel[running.name] || '处理'}…`
  const sources = message.sources || []
  const documents = new Set(sources.filter(s => s.kind === 'document').map(s => s.id)).size
  const count = sources.filter(s => s.kind === 'experience').length
  const parts = [documents && `${documents} 份制度`, count && `${count} 条经验`].filter(Boolean)
  return `${parts.length ? `查阅了 ${parts.join('、')}` : '检索过程'} · ${tools.length} 步`
}
/** 生成中的过程说明：模型调用工具前说的话，显示在过程区外，与正文区分；本轮结束后只留在各步骤里。 */
function liveNote(message: Message, index: number) {
  if (!chat.busy || index !== chat.messages.length - 1) return ''
  return message.note || message.tools?.at(-1)?.note || ''
}
/** 一步工具调用的结果说明。 */
function toolResult(tool: Tool) {
  const result = tool.result
  if (tool.name === 'ask_question') return result ? `回答：${result.answer}` : tool.status === 'waiting' ? '等待回答' : ''
  if (!result) return tool.status === 'done' ? '未取得结果' : ''
  if (tool.name === 'search_documents') {
    return `命中制度 ${result.items} 条（来自 ${result.documents} 份文件）· 经验 ${result.experiences} 条`
  }
  if (tool.name === 'locate_document_structure') return `找到 ${result.total} 处`
  if (tool.name === 'query_table') return `返回 ${result.rows} 行`
  if (tool.name === 'read_page') {
    return `《${result.title}》第 ${result.pages?.join('、')} 页${result.images ? ` · 其中 ${result.images} 页看图片` : ''}`
  }
  if (result.experience !== undefined) return `经验全文 · ${result.experience}`
  const path = (result.path || []).filter(label => label !== result.title).join(' / ')
  const pages = result.pages?.length ? `第 ${result.pages.join('、')} 页` : ''
  return [`《${result.title}》${path}`, scopeLabel[tool.input.scope || 'node'], pages].filter(Boolean).join(' · ')
}

/** 打开制度引用：高亮本条回答在该页检索或读取过的段落。 */
function openDocument(message: Message, id: string, page: number) {
  const source = message.sources?.find(s => s.kind === 'document' && s.id === id && s.page === page)
  evidence.value = { kind: 'document', id, page, nodes: source?.kind === 'document' ? source.nodes : [] }
}
function openExperience(id: string) {
  void guard(async () => {
    await experiences.refresh()
    if (!experiences.availableIds.includes(id)) { ElMessage.warning('经验已下架'); return }
    evidence.value = { kind: 'experience', id }
  })
}
function openSource(message: Message, source: Source) {
  if (source.kind === 'experience') openExperience(source.id)
  else openDocument(message, source.id, source.page)
}
/** 已生成完的回答：显示复制、赞踩和提示。生成中的最后一条不算；等待追问回答的那一条不能评价。 */
const finished = (message: Message, index: number) => Boolean(message.text) && !(chat.busy && index === chat.messages.length - 1)
const rateable = (message: Message, index: number) => finished(message, index)
  && !(chat.current?.status === 'waiting' && index === chat.messages.length - 1)
function setRating(index: number, value: Rating | undefined) {
  const feedback = chat.current!.feedback
  if (value) feedback[index] = value
  else delete feedback[index]
}
/** 回答里的经验草稿：生成完才换成卡片；生成中照原文显示。 */
const parsed = (message: Message, index: number) =>
  finished(message, index) ? parseExperienceDrafts(message.text) : { body: message.text, drafts: [] }
/** 本对话里已从经验卡片保存过的经验，键为“回答位置:卡片序号”。 */
const savedDrafts = ref<Record<string, OwnExperience>>({})
const draftKey = (index: number, ordinal: number) => `${index}:${ordinal}`
watch(() => chat.current?.id, async id => {
  savedDrafts.value = {}
  if (!id) return
  try {
    const rows = await api<OwnExperience[]>(`/experiences/mine?conversation_id=${encodeURIComponent(id)}`)
    if (chat.current?.id !== id) return
    savedDrafts.value = Object.fromEntries(rows.filter(row => row.source)
      .map(row => [draftKey(row.source!.message_index, row.source!.ordinal), row]))
  } catch { /* 取不到时卡片按未保存显示，重复提交会被后端拦下 */ }
}, { immediate: true })
async function copyAnswer(text: string) {
  await guard(async () => {
    await navigator.clipboard.writeText(text)
    ElMessage.success('已复制回答')
  })
}
function composerKey(event: KeyboardEvent) {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) { event.preventDefault(); if (canSend()) void send() }
}

// 地址里的会话 ID 决定显示哪个会话；没有 ID 时是新对话。
watch(() => route.params.id as string | undefined, async id => {
  if (!id) { evidence.value = null; if (chat.current) chat.startNew(); await scrollDown(); return }
  if (id === chat.current?.id) { await scrollDown(); return }
  evidence.value = null
  try {
    await chat.open(id)
    await Promise.all([library.loadDocuments(), experiences.refresh()])
    await scrollDown()
  } catch (error) {
    if (isAbortError(error)) return
    showError(error)
    await router.replace({ name: 'chat' })
  }
}, { immediate: true })

/** 制度引用显示当前显示名（改名后历史回答也随之更新）；已删除的保留当时的名称。 */
const sourceTitle = (source: Source) =>
  source.kind === 'document' ? library.titles.get(source.id) ?? source.title : source.title
</script>

<template>
  <section class="chat">
    <div class="column">
      <div v-if="!auth.modelReady" class="notice">
        <el-icon><WarningFilled /></el-icon>模型尚未配置，暂不能对话。知识库可正常使用。
      </div>
      <div ref="scrollArea" class="scroll" @scroll="onScroll">
        <div v-if="!chat.messages.length" class="welcome">
          <div class="welcome-icon"><el-icon><ChatDotRound /></el-icon></div>
          <h1>你好，{{ auth.user?.name }}。今天要办什么事？</h1>
          <p>说清要办的事，我会查找制度和同事经验，需要时向你确认细节。</p>
          <div v-if="examples.length" class="examples">
            <button v-for="example in examples" :key="example" :disabled="chat.busy || !auth.modelReady" @click="send(example)">
              <span>{{ example }}</span><el-icon><ArrowRight /></el-icon>
            </button>
          </div>
          <el-button v-if="auth.isSuper" class="edit-examples" link type="primary" @click="editExamples">
            {{ examples.length ? '编辑推荐问题' : '设置推荐问题' }}
          </el-button>
        </div>
        <div v-else class="thread">
          <template v-for="(message, index) in chat.messages" :key="index">
            <div v-if="message.role === 'user'" class="user">
              <div>
                <div v-if="message.images?.length" class="user-images">
                  <el-image
                    v-for="(image, n) in message.images" :key="image" :src="imageSrc(chat.current?.id, image)" fit="cover"
                    :preview-src-list="message.images.map(item => imageSrc(chat.current?.id, item))" :initial-index="n"
                    preview-teleported hide-on-click-modal
                  />
                </div>
                <div v-if="message.text" class="user-text">{{ message.text }}</div>
              </div>
            </div>
            <article v-else class="assistant">
              <div class="mark">办</div>
              <div class="body">
                <details v-if="message.tools?.length" class="process">
                  <summary>
                    <el-icon><List /></el-icon>{{ processTitle(message) }}<el-icon class="chevron"><ArrowDown /></el-icon>
                  </summary>
                  <ol>
                    <li v-for="(tool, step) in message.tools" :key="tool.id">
                      <span class="step">{{ step + 1 }}</span>
                      <div>
                        <p v-if="tool.note" class="note">{{ tool.note }}</p>
                        <strong>{{ toolLabel[tool.name] || tool.name }}</strong>
                        <p v-if="tool.input.queries || tool.input.keywords || tool.input.query || tool.input.question">
                          <span v-for="query in tool.input.queries || tool.input.keywords || []" :key="query" class="query">{{ query }}</span>
                          <span v-if="tool.input.query" class="query">{{ tool.input.query }}</span>
                          <template v-if="tool.input.question">{{ tool.input.question }}</template>
                        </p>
                        <p v-if="toolResult(tool)">{{ toolResult(tool) }}</p>
                        <p v-else-if="tool.status === 'running'" class="running">进行中…</p>
                      </div>
                    </li>
                  </ol>
                </details>
                <p v-if="liveNote(message, index)" class="live-note">{{ liveNote(message, index) }}</p>
                <Markdown
                  v-if="message.text" :text="parsed(message, index).body"
                  :available-document-ids="library.availableIds" :available-experience-ids="experiences.availableIds"
                  @document="(id, page) => openDocument(message, id, page)" @experience="openExperience"
                />
                <p v-else-if="chat.busy && index === chat.messages.length - 1" class="thinking">{{ chat.waitingInQueue ? '排队中…' : (waited ? `正在思考… ${waited}` : '正在思考…') }}</p>
                <template v-if="chat.current">
                  <ExperienceDraftCard
                    v-for="(draft, n) in parsed(message, index).drafts" :key="`${chat.current.id}:${index}:${n}`"
                    :draft="draft" :conversation-id="chat.current.id" :message-index="index" :ordinal="n"
                    :saved="savedDrafts[draftKey(index, n)]" :tag-options="experiences.tags"
                    @saved="row => savedDrafts[draftKey(index, n)] = row"
                  />
                </template>
                <details v-if="message.sources?.length" class="sources">
                  <summary>查阅资料 {{ message.sources.length }} 条<el-icon class="chevron"><ArrowDown /></el-icon></summary>
                  <div class="source-list">
                  <button
                    v-for="source in message.sources" :key="sourceKey(source)" :disabled="!available(source)"
                    :class="{ on: shown(source), gone: !available(source) }" @click="openSource(message, source)"
                  >
                    <i :class="source.kind">{{ source.kind === 'experience' ? '经验' : '制度' }}</i>
                    {{ sourceTitle(source) }}<template v-if="source.kind === 'document'"> · 第 {{ source.page }} 页</template>
                    <template v-if="!available(source)">{{ source.kind === 'experience' ? '（已下架）' : '（资料已删除）' }}</template>
                  </button>
                  </div>
                </details>
                <button
                  v-if="finished(message, index)"
                  class="copy-answer" type="button" @click="copyAnswer(message.text)"
                ><el-icon><CopyDocument /></el-icon>复制</button>
                <AnswerRating
                  v-if="chat.current && rateable(message, index)" :key="`${chat.current.id}:${index}`"
                  :conversation-id="chat.current.id" :index="index" :value="chat.current.feedback[index]"
                  @change="value => setRating(index, value)"
                />
                <p v-if="finished(message, index)" class="answer-notice">
                  <el-icon><WarningFilled /></el-icon><span>{{ ANSWER_NOTICE }}</span>
                </p>
              </div>
            </article>
          </template>
          <div v-if="chat.current?.pending.length && !chat.busy" class="questions">
            <h3>补充一点信息，继续办理</h3>
            <div v-for="question in chat.current.pending" :key="question.id" class="question">
              <label :for="question.id">{{ question.question }}</label>
              <div v-if="question.options?.length" class="options">
                <button v-for="option in question.options" :key="option" :class="{ on: chat.answers[question.id] === option }" @click="chat.answers[question.id] = option">{{ option }}</button>
              </div>
              <el-input :id="question.id" v-model="chat.answers[question.id]" placeholder="也可以直接输入你的回答" :maxlength="12000" />
            </div>
            <el-button type="primary" :disabled="!chat.readyAnswers || !auth.modelReady" @click="send()">提交回答并继续</el-button>
          </div>
          <el-alert v-if="chat.current?.error" :title="chat.current.error" type="warning" show-icon :closable="false" />
        </div>
      </div>
      <div class="composer-area">
        <button v-if="!following && chat.messages.length" class="latest" type="button" @click="jumpToLatest">
          <el-icon><ArrowDown /></el-icon>回到最新
        </button>
        <div v-if="chat.busy" class="status">
          <template v-if="chat.waitingInQueue">
            <span>排队中：已有 {{ MAX_PARALLEL }} 个对话在生成，轮到后自动开始</span>
            <el-button size="small" @click="guard(() => chat.stop())">取消排队</el-button>
          </template>
          <template v-else>
            <span>正在处理你的问题…<template v-if="waited">已用 {{ waited }}</template></span><el-button size="small" @click="guard(() => chat.stop())">停止生成</el-button>
          </template>
        </div>
        <div v-else-if="chat.current && statusLabel[chat.current.status]" class="status">
          <span>{{ statusLabel[chat.current.status] }}</span>
        </div>
        <div class="composer" :class="{ disabled: chat.busy || Boolean(chat.current?.pending.length) }">
          <div v-if="chat.draftImages.length || compressing" class="draft-images">
            <div v-for="(image, n) in chat.draftImages" :key="n" class="draft-image">
              <img :src="image" alt="待发送的图片" />
              <button type="button" aria-label="移除图片" :disabled="composerLocked()" @click="chat.draftImages.splice(n, 1)"><el-icon><Close /></el-icon></button>
            </div>
            <div v-if="compressing" class="draft-image loading">处理中…</div>
          </div>
          <textarea
            ref="composerInput" v-model="chat.draft" aria-label="输入办事问题" rows="1" maxlength="12000"
            :disabled="composerLocked()"
            :placeholder="chat.current?.pending.length ? '请先回答上方问题' : auth.imageInput ? '描述你要办的事，可粘贴或添加图片…' : '描述你要办的事，或继续追问…'"
            @keydown="composerKey" @paste="pasteImages"
          ></textarea>
          <div class="composer-foot">
            <div class="composer-tools">
              <template v-if="auth.imageInput">
                <input ref="imageInput" type="file" accept="image/*" multiple hidden @change="pickImages" />
                <el-tooltip :content="`添加图片（最多 ${auth.maxImages} 张）`" placement="top">
                  <button
                    type="button" class="attach" aria-label="添加图片"
                    :disabled="composerLocked() || chat.draftImages.length + compressing >= auth.maxImages"
                    @click="imageInput?.click()"
                  ><el-icon><Picture /></el-icon></button>
                </el-tooltip>
              </template>
              <span>Enter 发送 · Shift + Enter 换行</span>
            </div>
            <el-button type="primary" :disabled="!canSend()" :icon="ArrowRight" aria-label="发送消息" @click="send()" />
          </div>
        </div>
      </div>
    </div>
    <EvidencePanel v-if="evidence" :evidence="evidence" @close="evidence = null" />
    <el-dialog v-model="editingExamples" title="编辑推荐问题" width="560px" append-to-body>
      <p class="examples-hint">每行一个问题，最多 {{ MAX_EXAMPLES }} 条，所有人的新对话页都会显示。全部清空后不显示推荐问题。</p>
      <el-input v-model="examplesDraft" type="textarea" :autosize="{ minRows: 6, maxRows: 14 }" placeholder="例如：出差住宿的报销限额是多少？" />
      <template #footer>
        <el-button @click="editingExamples = false">取消</el-button>
        <el-button type="primary" :loading="savingExamples" @click="saveExamples">保存</el-button>
      </template>
    </el-dialog>
  </section>
</template>

<style scoped>
.chat { flex: 1; min-height: 0; display: flex; color: var(--text); font-size: var(--fs); }
.column { flex: 1; min-width: 0; display: flex; flex-direction: column; }
.copy-answer { display: inline-flex; align-items: center; gap: 4px; height: 28px; margin-top: 10px; padding: 0 10px; border: 1px solid transparent; border-radius: var(--radius-s); background: none; color: var(--text-2); font-size: var(--fs-xs); }
/* 回答下方的固定提示：分隔线隔开，灰色小字，不属于回答正文。 */
.answer-notice { display: flex; gap: 6px; margin: 10px 0 0; padding-top: 10px; border-top: 1px dashed var(--border); font-size: var(--fs-xs); line-height: 1.7; color: var(--text-3); user-select: none; }
.answer-notice .el-icon { flex-shrink: 0; margin-top: 3px; color: var(--warn-text); }
.copy-answer:hover { background: var(--surface-2); color: var(--primary); }
.notice { display: flex; align-items: center; gap: 8px; padding: 10px 24px; background: var(--warn-soft); color: var(--warn-text); font-size: var(--fs-s); }
.scroll { flex: 1; overflow-y: auto; }

.welcome { max-width: 640px; margin: 0 auto; padding: clamp(32px, 12vh, 120px) 28px 28px; text-align: center; }
.welcome-icon { width: 52px; height: 52px; margin: 0 auto 20px; display: grid; place-items: center; border-radius: var(--radius-l); background: var(--primary-soft); color: var(--primary); font-size: 26px; }
.welcome h1 { margin: 0 0 10px; font-size: 24px; font-weight: 600; }
.welcome p { margin: 0; color: var(--text-3); line-height: 1.8; }
.examples { display: grid; gap: 10px; margin-top: 28px; }
.edit-examples { margin-top: 12px; }
.examples-hint { margin: 0 0 12px; color: var(--text-3); font-size: var(--fs-xs); line-height: 1.6; }
.examples button { display: flex; align-items: center; gap: 12px; padding: 14px 16px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--surface); text-align: left; font-size: var(--fs); color: var(--text); transition: border-color .15s, box-shadow .15s; }
.examples button:hover:not(:disabled) { border-color: var(--primary); box-shadow: var(--shadow); }
.examples button:disabled { opacity: .55; cursor: not-allowed; }
.examples .el-icon { margin-left: auto; color: var(--text-3); }

.thread { max-width: 780px; margin: 0 auto; padding: 28px 28px 8px; }
.user { display: flex; justify-content: flex-end; margin-bottom: 24px; }
.user > div { max-width: 80%; padding: 11px 16px; border-radius: 12px 12px 4px 12px; background: var(--primary-soft); line-height: 1.75; overflow-wrap: anywhere; }
.user-text { white-space: pre-wrap; }
.assistant { display: flex; gap: 12px; margin-bottom: 28px; }
.mark { flex-shrink: 0; width: 30px; height: 30px; display: grid; place-items: center; border-radius: var(--radius); background: var(--primary); color: var(--on-primary); font-size: 15px; font-weight: 700; }
.body { flex: 1; min-width: 0; }
.thinking { margin: 4px 0 0; color: var(--text-3); }

.process { margin-bottom: 14px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--surface-2); font-size: var(--fs-s); }
.process summary { display: flex; align-items: center; gap: 8px; padding: 9px 12px; list-style: none; cursor: pointer; color: var(--text-2); }
.process summary::-webkit-details-marker { display: none; }
.chevron { margin-left: auto; transition: transform .15s; }
.process[open] .chevron, .sources[open] .chevron { transform: rotate(180deg); }
.process ol { margin: 0; padding: 2px 12px 12px; list-style: none; border-top: 1px solid var(--border); }
.process li { display: grid; grid-template-columns: 22px 1fr; gap: 8px; padding-top: 10px; }
.step { width: 20px; height: 20px; display: grid; place-items: center; border-radius: 50%; border: 1px solid var(--border-strong); background: var(--surface); font-size: var(--fs-xs); color: var(--text-3); }
.process strong { font-weight: 600; }
.process p { margin: 3px 0 0; line-height: 1.7; color: var(--text-2); overflow-wrap: anywhere; }
.query { display: inline-block; padding: 1px 8px; margin: 2px 4px 2px 0; border: 1px solid var(--border); border-radius: 4px; background: var(--surface); color: var(--text); }
.running { color: var(--text-3); }
/* 模型调用工具前的说明：属于过程，比正文小、浅，左侧竖线与步骤内容区分。 */
.process p.note { margin: 0 0 6px; padding-left: 8px; border-left: 2px solid var(--border-strong); font-size: var(--fs-xs); color: var(--text-3); white-space: pre-wrap; }
/* 生成中正在进行的过程说明：样式同步骤里的说明，不当作回答。 */
.live-note { margin: 0 0 14px; padding-left: 8px; border-left: 2px solid var(--border-strong); font-size: var(--fs-xs); line-height: 1.7; color: var(--text-3); white-space: pre-wrap; }

/* 查阅资料默认折叠，只显示条数。 */
.sources { margin-top: 6px; padding-top: 12px; border-top: 1px solid var(--border); }
.sources summary { display: inline-flex; align-items: center; gap: 4px; list-style: none; cursor: pointer; font-size: var(--fs-xs); color: var(--text-3); }
.sources summary::-webkit-details-marker { display: none; }
.sources summary:hover { color: var(--primary); }
.source-list { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-top: 8px; }
.sources button { display: inline-flex; align-items: center; gap: 6px; min-height: 28px; padding: 3px 10px 3px 4px; border: 1px solid var(--border); border-radius: var(--radius-s); background: var(--surface); font-size: var(--fs-xs); color: var(--text-2); text-align: left; }
.sources button:hover:not(:disabled) { border-color: var(--primary); }
.sources button.on { border-color: var(--primary); box-shadow: 0 0 0 2px var(--primary-line); }
.sources button.gone { color: var(--text-3); text-decoration: line-through; cursor: not-allowed; }
.sources i { flex-shrink: 0; padding: 0 6px; border-radius: 4px; font-style: normal; line-height: 20px; }
.sources i.document { background: var(--doc-soft); color: var(--doc); }
.sources i.experience { background: var(--exp-soft); color: var(--exp); }
.sources .gone i { background: var(--neutral-tag); color: var(--text-3); }

.questions { margin: 0 0 24px 42px; padding: 18px 20px; border: 1px solid var(--primary-line); border-radius: var(--radius-l); background: var(--primary-soft); }
.questions h3 { margin: 0 0 14px; font-size: var(--fs); font-weight: 600; }
.question { margin-bottom: 16px; }
.question label { display: block; margin-bottom: 8px; font-size: var(--fs); }
.options { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 10px; }
.options button { padding: 6px 14px; border: 1px solid var(--border-strong); border-radius: var(--radius-s); background: var(--surface); font-size: var(--fs-s); color: var(--text); }
.options button.on { border-color: var(--primary); background: var(--primary); color: var(--on-primary); }

.composer-area { position: relative; padding: 8px 28px 16px; }
.latest { position: absolute; bottom: 100%; left: 50%; transform: translate(-50%, -8px); display: inline-flex; align-items: center; gap: 4px; height: 30px; padding: 0 12px; border: 1px solid var(--border-strong); border-radius: 15px; background: var(--surface); box-shadow: var(--shadow); color: var(--text-2); font-size: var(--fs-xs); }
.latest:hover { border-color: var(--primary); color: var(--primary); }
.status { max-width: 780px; margin: 0 auto 8px; display: flex; align-items: center; justify-content: space-between; font-size: var(--fs-s); color: var(--text-3); }
.composer { max-width: 780px; margin: 0 auto; padding: 12px 14px 10px; border: 1px solid var(--border-strong); border-radius: var(--radius-l); background: var(--surface); box-shadow: var(--shadow); }
.composer:focus-within { border-color: var(--primary); }
.composer.disabled { background: var(--surface-2); }
.composer textarea { width: 100%; min-height: 46px; border: 0; outline: 0; resize: none; background: none; font: inherit; line-height: 1.7; color: var(--text); }
.composer textarea::placeholder { color: var(--text-3); }
.composer-foot { display: flex; align-items: center; justify-content: space-between; font-size: var(--fs-xs); color: var(--text-3); }
.composer-foot .el-button { width: 36px; height: 32px; padding: 0; }
.composer-tools { display: flex; align-items: center; gap: 8px; }
.attach { display: grid; place-items: center; width: 30px; height: 30px; border: 0; border-radius: var(--radius-s); background: none; color: var(--text-2); font-size: 18px; }
.attach:hover:not(:disabled) { background: var(--surface-2); color: var(--primary); }
.attach:disabled { opacity: .45; cursor: not-allowed; }
/* 待发送的图片：输入框上方一排缩略图，右上角可移除。 */
.draft-images { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 8px; }
.draft-image { position: relative; width: 64px; height: 64px; border: 1px solid var(--border); border-radius: var(--radius-s); overflow: hidden; background: var(--surface-2); }
.draft-image img { width: 100%; height: 100%; object-fit: cover; }
.draft-image button { position: absolute; top: 2px; right: 2px; display: grid; place-items: center; width: 18px; height: 18px; padding: 0; border: 0; border-radius: 50%; background: rgba(0, 0, 0, .55); color: #fff; font-size: 12px; }
.draft-image.loading { display: grid; place-items: center; font-size: var(--fs-xs); color: var(--text-3); }
/* 用户消息里的图片：缩略图，点开可放大。 */
.user-images { display: flex; flex-wrap: wrap; gap: 6px; }
.user-images + .user-text { margin-top: 8px; }
.user-images .el-image { width: 96px; height: 96px; border-radius: var(--radius-s); cursor: zoom-in; }

@media (max-width: 700px) {
  .thread { padding: 16px 12px 8px; }
  /* 手机上去掉回答左侧的“办”字标，正文用满整行宽度。 */
  .mark { display: none; }
  .user > div { max-width: 88%; }
  .composer-area { padding: 6px 10px 10px; }
  .questions { margin-left: 0; padding: 14px; }
  /* 手机没有 Shift 键，不显示快捷键说明；输入框空着时只占一行。 */
  .composer-tools > span { display: none; }
  .composer { padding: 8px 10px 6px; }
  .composer textarea { min-height: 28px; }
  .welcome { padding: 32px 16px 20px; }
  .welcome h1 { font-size: var(--fs-xl); }
  .examples { margin-top: 20px; }
}
</style>
