<script setup lang="ts">
/** 管理员查看回答反馈：按条件筛选、查看反馈时的问答快照、标记处理、导出。 */
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { Download } from '@element-plus/icons-vue'
import { api, isAbortError, type Message, type Source } from '../api'
import {
  feedbackStatusText, feedbackStatusType, reasons, reasonText,
  type FeedbackDetail, type FeedbackPage, type FeedbackStatus, type Reason,
} from '../answerFeedback'
import EvidencePanel, { type Evidence } from '../components/EvidencePanel.vue'
import Markdown from '../components/Markdown.vue'
import { sourceKey } from '../composables/useChatSession'
import { day } from '../experience'
import { guard, showError } from '../feedback'
import { useExperienceStore } from '../stores/experiences'
import { useLibraryStore } from '../stores/library'

const route = useRoute()
const router = useRouter()
const library = useLibraryStore()
const experiences = useExperienceStore()
const toolLabel: Record<string, string> = { search_documents: '搜索正文', query_table: '查表格', read_page: '看原页', ask_question: '询问用户' }

const filters = reactive({
  rating: '' as '' | 'up' | 'down', reason: '' as '' | Reason, status: '' as '' | FeedbackStatus,
  model: '', prompt_version: '', q: '', range: null as [Date, Date] | null,
})
/** 搜索框的输入，回车或失焦后才作为筛选条件。 */
const keyword = ref('')
const page = ref(1)
const data = ref<FeedbackPage | null>(null)
const loading = ref(true)
const current = ref<FeedbackDetail | null>(null)
const form = reactive({ status: 'new' as FeedbackStatus, admin_note: '' })
const saving = ref(false)
const evidence = ref<Evidence | null>(null)

/** 筛选条件转成查询参数；日期按本地日期的整天计。 */
const query = computed(() => {
  const params = new URLSearchParams()
  for (const key of ['rating', 'reason', 'status', 'q'] as const) if (filters[key].trim()) params.set(key, filters[key].trim())
  // 模型和提示词版本可能是空字符串（上线前的旧回答），用 “-” 表示选了“未记录”。
  for (const key of ['model', 'prompt_version'] as const) if (filters[key]) params.set(key, filters[key] === '-' ? '' : filters[key])
  if (filters.range) {
    const [start, end] = filters.range
    params.set('start', start.toISOString())
    params.set('end', new Date(end.getFullYear(), end.getMonth(), end.getDate() + 1).toISOString())
  }
  return params
})

async function load() {
  loading.value = true
  try { data.value = await api<FeedbackPage>(`/admin/feedback?${query.value}&page=${page.value}`) }
  catch (error) { showError(error, '加载失败') }
  finally { loading.value = false }
}
watch(query, () => { page.value = 1; void load() })
watch(page, () => void load())

watch(() => route.params.id as string | undefined, async (id, _, onCleanup) => {
  evidence.value = null
  if (!id) { current.value = null; return }
  const request = new AbortController()
  onCleanup(() => request.abort())
  try {
    current.value = await api<FeedbackDetail>(`/admin/feedback/${id}`, { signal: request.signal })
    Object.assign(form, { status: current.value.status, admin_note: current.value.admin_note })
  } catch (error) {
    if (isAbortError(error)) return
    showError(error)
    await router.replace({ name: 'feedback' })
  }
}, { immediate: true })

function select(id: string) { void router.push({ name: 'feedback', params: { id } }) }

async function handle() {
  if (!current.value) return
  saving.value = true
  try {
    current.value = await api<FeedbackDetail>(`/admin/feedback/${current.value.id}`, { method: 'PATCH', body: JSON.stringify(form) })
    ElMessage.success('已保存')
    await load()
  } catch (error) { showError(error, '保存失败') }
  finally { saving.value = false }
}

function exportAs(format: 'csv' | 'jsonl') {
  window.location.href = `/api/admin/feedback/export?${query.value}&format=${format}`
}

const sourceAvailable = (source: Source) =>
  (source.kind === 'experience' ? experiences.availableIds : library.availableIds).includes(source.id)
function openSource(source: Source) {
  evidence.value = source.kind === 'experience'
    ? { kind: 'experience', id: source.id }
    : { kind: 'document', id: source.id, page: source.page, nodes: source.nodes }
}
function openDocument(id: string, page: number) {
  const source = current.value?.sources.find(s => s.kind === 'document' && s.id === id && s.page === page)
  evidence.value = { kind: 'document', id, page, nodes: source?.kind === 'document' ? source.nodes : [] }
}
const toolQueries = (tool: FeedbackDetail['tools'][number]) =>
  [...(tool.input.queries || tool.input.keywords || []), tool.input.query, tool.input.question].filter(Boolean)
const roleText = (message: Pick<Message, 'role'>) => message.role === 'user' ? '员工' : '助手'

onMounted(() => guard(async () => {
  await Promise.all([load(), library.loadDocuments(), experiences.refresh()])
}))
/** 制度引用显示当前显示名（改名后历史回答也随之更新）；已删除的保留当时的名称。 */
const sourceTitle = (source: Source) =>
  source.kind === 'document' ? library.titles.get(source.id) ?? source.title : source.title
</script>

<template>
  <section class="feedback-page">
    <div class="toolbar">
      <div class="stats" v-if="data">
        <span>赞 <b>{{ data.stats.up }}</b></span>
        <span>踩 <b>{{ data.stats.down }}</b></span>
        <span>踩的比例 <b>{{ data.stats.up + data.stats.down ? Math.round(data.stats.down * 100 / (data.stats.up + data.stats.down)) : 0 }}%</b></span>
        <span>待处理 <b>{{ data.stats.pending }}</b></span>
        <small>按当前筛选统计，不含员工已撤销的</small>
      </div>
      <div class="filters">
        <el-select v-model="filters.rating" placeholder="赞 / 踩" clearable size="small">
          <el-option label="赞" value="up" /><el-option label="踩" value="down" />
        </el-select>
        <el-select v-model="filters.reason" placeholder="原因" clearable size="small">
          <el-option v-for="reason in reasons" :key="reason" :label="reasonText[reason]" :value="reason" />
        </el-select>
        <el-select v-model="filters.status" placeholder="状态" clearable size="small">
          <el-option v-for="(text, key) in feedbackStatusText" :key="key" :label="text" :value="key" />
        </el-select>
        <el-select v-model="filters.model" placeholder="模型" clearable size="small">
          <el-option v-for="model in data?.models || []" :key="model" :label="model || '未记录'" :value="model || '-'" />
        </el-select>
        <el-select v-model="filters.prompt_version" placeholder="提示词版本" clearable size="small">
          <el-option v-for="version in data?.prompt_versions || []" :key="version" :label="version || '未记录'" :value="version || '-'" />
        </el-select>
        <el-date-picker v-model="filters.range" type="daterange" size="small" start-placeholder="开始日期" end-placeholder="结束日期" range-separator="至" />
        <el-input v-model="keyword" placeholder="搜索问题、回答、说明" clearable size="small" class="search" @change="filters.q = keyword" />
        <el-dropdown @command="exportAs">
          <el-button size="small" :icon="Download">导出</el-button>
          <template #dropdown>
            <el-dropdown-menu>
              <el-dropdown-item command="csv">Excel 表格（CSV）</el-dropdown-item>
              <el-dropdown-item command="jsonl">完整记录（JSONL）</el-dropdown-item>
            </el-dropdown-menu>
          </template>
        </el-dropdown>
      </div>
    </div>
    <div class="split">
      <aside class="list-pane" v-loading="loading">
        <div class="list">
          <button v-for="item in data?.items || []" :key="item.id" class="list-item" :class="{ on: item.id === current?.id }" @click="select(item.id)">
            <span class="item-labels">
              <span class="kind-tag" :class="item.rating">{{ item.rating === 'up' ? '赞' : '踩' }}</span>
              <el-tag :type="feedbackStatusType[item.status]" size="small" effect="light">{{ feedbackStatusText[item.status] }}</el-tag>
              <span v-if="item.withdrawn" class="kind-tag gone">员工已撤销</span>
              <span v-for="reason in item.reasons" :key="reason" class="kind-tag warn">{{ reasonText[reason] }}</span>
            </span>
            <span class="item-meta">{{ item.user_name }} · {{ day(item.created_at) }}<template v-if="item.model"> · {{ item.model }}</template></span>
            <span class="item-text">{{ item.question }}</span>
          </button>
          <el-empty v-if="!loading && !data?.items.length" :image-size="72" description="暂时没有反馈" />
        </div>
        <div v-if="data && data.total > data.page_size" class="list-foot pager">
          <el-pagination v-model:current-page="page" :page-size="data.page_size" :total="data.total" layout="prev, pager, next" small />
        </div>
      </aside>

      <section class="pane">
        <template v-if="current">
          <header class="pane-head detail-meta">
            <span class="kind-tag" :class="current.rating">{{ current.rating === 'up' ? '赞' : '踩' }}</span>
            <span v-if="current.withdrawn" class="kind-tag gone">员工已撤销</span>
            <span>{{ current.user_name }} · {{ day(current.created_at) }}</span>
            <span class="versions">模型 {{ current.model || '未记录' }} · 提示词 {{ current.prompt_version || '未记录' }} · 索引 {{ current.index_version || '未记录' }}</span>
          </header>
          <div class="detail" :key="current.id">
            <div v-if="current.rating === 'down'" class="complaint">
              <strong>员工反馈</strong>
              <p v-if="current.reasons.length"><span v-for="reason in current.reasons" :key="reason" class="kind-tag warn">{{ reasonText[reason] }}</span></p>
              <p v-if="current.comment" class="comment">{{ current.comment }}</p>
              <p v-if="!current.reasons.length && !current.comment" class="muted">没有填写原因和说明</p>
            </div>
            <details v-if="current.context.length" class="context">
              <summary>之前的 {{ current.context.length }} 条对话</summary>
              <div v-for="(item, index) in current.context" :key="index" class="turn"><b>{{ roleText(item) }}</b><p>{{ item.text }}</p></div>
            </details>
            <label>问题</label>
            <p class="question">{{ current.question }}</p>
            <label>回答</label>
            <div class="answer">
              <Markdown :text="current.answer" :available-document-ids="library.availableIds" :available-experience-ids="experiences.availableIds"
                @document="openDocument" @experience="id => evidence = { kind: 'experience', id }" />
            </div>
            <template v-if="current.sources.length">
              <label>查阅资料</label>
              <div class="sources">
                <button v-for="source in current.sources" :key="sourceKey(source)" :disabled="!sourceAvailable(source)" @click="openSource(source)">
                  <i :class="source.kind">{{ source.kind === 'experience' ? '经验' : '制度' }}</i>
                  {{ sourceTitle(source) }}<template v-if="source.kind === 'document'"> · 第 {{ source.page }} 页</template>
                  <template v-if="!sourceAvailable(source)">（已删除或下架）</template>
                </button>
              </div>
            </template>
            <template v-if="current.tools.length">
              <label>检索过程</label>
              <ol class="tools">
                <li v-for="tool in current.tools" :key="tool.id">
                  {{ toolLabel[tool.name] || tool.name }}<span v-for="text in toolQueries(tool)" :key="text" class="query">{{ text }}</span>
                </li>
              </ol>
            </template>
            <label for="feedback-note">处理</label>
            <el-radio-group v-model="form.status" size="small">
              <el-radio-button v-for="(text, key) in feedbackStatusText" :key="key" :value="key">{{ text }}</el-radio-button>
            </el-radio-group>
            <el-input id="feedback-note" v-model="form.admin_note" type="textarea" :autosize="{ minRows: 2, maxRows: 6 }" maxlength="1000" placeholder="备注，仅管理员可见，例如原因分析、已做的修改" />
            <div><el-button type="primary" size="small" :loading="saving" @click="handle">保存</el-button></div>
          </div>
        </template>
        <div v-else-if="!loading" class="pane-empty"><el-empty :image-size="88" description="从左侧选择一条反馈" /></div>
      </section>
      <EvidencePanel v-if="evidence" :evidence="evidence" @close="evidence = null" />
    </div>
  </section>
</template>

<style scoped>
.feedback-page { flex: 1; min-height: 0; display: flex; flex-direction: column; background: var(--bg); }
.toolbar { display: grid; gap: 10px; padding: 12px 16px; background: var(--surface); border-bottom: 1px solid var(--border); font-size: var(--fs-s); color: var(--text-2); }
.stats { display: flex; flex-wrap: wrap; align-items: baseline; gap: 18px; }
.stats b { margin-left: 4px; font-size: var(--fs-l); color: var(--text); }
.stats small { font-size: var(--fs-xs); color: var(--text-3); }
.filters { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.filters .el-select { width: 120px; }
.filters .search { width: 200px; }
.filters :deep(.el-date-editor) { width: 240px; flex-grow: 0; }
.item-labels, .detail-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
.list-item .item-meta { display: block; margin: 6px 0 4px; }
.kind-tag.up { background: var(--primary-soft); color: var(--primary); }
.kind-tag.down { background: var(--warn-soft); color: var(--danger); }
.kind-tag.gone { background: var(--neutral-tag); color: var(--text-3); }
.pager { display: flex; justify-content: center; }
.detail-meta { font-size: var(--fs-s); color: var(--text-2); gap: 10px; }
.versions { margin-left: auto; font-size: var(--fs-xs); color: var(--text-3); }
.detail { flex: 1; min-height: 0; overflow: auto; display: grid; align-content: start; gap: 8px; padding: 16px clamp(16px, 3vw, 36px) 24px; font-size: var(--fs); }
.detail label { margin-top: 8px; font-weight: 600; }
.complaint { padding: 12px; border: 1px solid var(--exp-line); border-radius: var(--radius); background: var(--warn-soft); }
.complaint p { display: flex; flex-wrap: wrap; gap: 6px; margin: 8px 0 0; }
.complaint .comment { display: block; white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.7; }
.muted { color: var(--text-3); }
.context { padding: 10px 12px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--surface); font-size: var(--fs-s); }
.context summary { cursor: pointer; color: var(--text-2); }
.turn { margin-top: 8px; }
.turn p { margin: 2px 0 0; white-space: pre-wrap; overflow-wrap: anywhere; color: var(--text-2); line-height: 1.7; }
.question { margin: 0; padding: 10px 12px; border-radius: var(--radius); background: var(--primary-soft); white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.7; }
.answer { padding: 10px 14px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--surface); }
.sources { display: flex; flex-wrap: wrap; gap: 8px; }
.sources button { display: inline-flex; align-items: center; gap: 6px; min-height: 28px; padding: 3px 10px 3px 4px; border: 1px solid var(--border); border-radius: var(--radius-s); background: var(--surface); font-size: var(--fs-xs); color: var(--text-2); text-align: left; }
.sources button:hover:not(:disabled) { border-color: var(--primary); }
.sources button:disabled { color: var(--text-3); text-decoration: line-through; cursor: not-allowed; }
.sources i { flex-shrink: 0; padding: 0 6px; border-radius: 4px; font-style: normal; line-height: 20px; }
.sources i.document { background: var(--doc-soft); color: var(--doc); }
.sources i.experience { background: var(--exp-soft); color: var(--exp); }
.tools { margin: 0; padding-inline-start: 22px; font-size: var(--fs-s); color: var(--text-2); }
.tools li + li { margin-top: 4px; }
.query { display: inline-block; padding: 0 8px; margin-left: 6px; border: 1px solid var(--border); border-radius: 4px; background: var(--surface); color: var(--text); }
</style>
