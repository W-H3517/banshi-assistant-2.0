<script setup lang="ts">
/**
 * 制度阅读器，知识库和聊天证据栏共用。
 * 两种模式：切分预览（默认，叠加检索片段的高亮）和原文（只显示 PDF）。
 * 传入 focusNodes 时，属于这些段落的片段作为“被引用片段”突出显示并滚动到位。
 * citing（聊天证据栏）：只显示原文和被引用处的荧光标记，顶部列出引用位置；管理员可切到切分预览。
 */
import { computed, nextTick, onBeforeUnmount, ref, shallowRef, triggerRef, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { VuePDF } from '@tato30/vue-pdf/minimal'
import { getDocument, GlobalWorkerOptions, type PDFDocumentLoadingTask } from 'pdfjs-dist'
import workerUrl from 'pdfjs-dist/build/pdf.worker.min.mjs?url'
import { api, isAbortError, sessionSignal, type Document, type FormTemplate } from '../api'
import FormTemplateDialog from './FormTemplateDialog.vue'

interface Region { page: number; x: number; y: number; width: number; height: number }
interface Mark { id: string; excluded: boolean; problem: boolean; note: string; lost: boolean; updated_at: string; updated_by: string }
interface MarkEvent { action: string; note: string; created_at: string; actor: string }
interface Chunk {
  ordinal: number; node_id: string; parent_id: string | null; title: string; pages: number[]; content: string
  regions: Region[]; row?: number; row_node_id?: string; header_pages?: number[]
  /** 片段文字拆出的上文（帽句、表名与单位）和正文，content 为两者合起来的入库文字。 */
  context: string; body: string
  /** 片段含扫描识别页的文字。 */
  scanned: boolean
  source: { document_title: string; filename: string; chapter: string; article: string }
  // 以下为诊断信息，后端只返回给管理员。
  token_count?: number; location_status?: 'complete' | 'partial' | 'unlocated'
  boundary_status?: 'confirmed' | 'uncertain' | 'broken'; boundary_reasons?: string[]; warnings?: string[]
  /** 不参与检索及标记，只返回给管理员；员工拿不到不参与检索的片段。 */
  excluded?: boolean; mark?: Mark | null
  /** 片段整个落在填表模板页上，因此不参与检索。 */
  form_template?: boolean
}
interface Preview {
  pages: { number: number; width: number; height: number }[]
  chunks: Chunk[]; ocr_pages: number[]; warnings: string[]; document: Document
  removed_line_count?: number
  /** 本文件的填表模板，只返回给管理员。 */
  form_templates?: FormTemplate[]
}

const props = defineProps<{
  documentId: string
  /** 要定位到的页码。 */
  page?: number
  /** 被引用的段落（阅读单元节点 ID）；整表的节点对应它的各行片段。 */
  focusNodes?: string[]
  /** 窄栏布局：片段详情放在页面下方而不是右侧。 */
  stacked?: boolean
  /** 打开后直接选中的片段序号（片段标记列表用）。 */
  ordinal?: number
  /** 聊天里点开引用：默认看原文，只标出被引用处。 */
  citing?: boolean
}>()
const emit = defineEmits<{ loaded: [document: Document]; marked: [] }>()
GlobalWorkerOptions.workerSrc = workerUrl

/** cited：原文加被引用处标记，只在 citing 下使用。 */
const mode = ref<'chunks' | 'pdf' | 'cited'>(props.citing ? 'cited' : 'chunks')
const loading = ref(true)
const error = ref('')
const result = shallowRef<Preview>()
const pdf = shallowRef<PDFDocumentLoadingTask>()
const pdfPages = ref<{ cancel: () => void }[]>([])
const scrollArea = ref<HTMLElement>()
const currentPage = ref(1)
const pageWidth = ref(700)
/** 已进入可视范围、需要渲染的页；长文件只渲染看到的页。 */
const rendered = ref(new Set<number>())
const hovered = ref<number[]>([])
const pinned = ref<number | null>(null)
const pinnedGroup = ref<number[]>([])
const colors = ['var(--chunk-yellow)', 'var(--chunk-green)', 'var(--chunk-violet)', 'var(--chunk-orange)']
const statusLabels = { complete: '完整', partial: '部分', unlocated: '未定位' }
/** 逐个翻看某一类片段（未定位、不参与检索、有问题）时，上一/下一只在这类片段间切换。 */
type Group = 'unlocated' | 'excluded' | 'problem'
const groupLabels: Record<Group, string> = { unlocated: '未定位', excluded: '不参与', problem: '有问题' }
const browsing = ref<Group | null>(null)
const saving = ref(false)
const noteDraft = ref('')
const history = ref<MarkEvent[]>()
const templateOpen = ref(false)
const editing = ref<FormTemplate | null>(null)
/** 模板首页 → 模板，用于在页面上方显示模板标签。 */
const templateAt = computed(() => new Map((result.value?.form_templates || []).map(t => [t.first_page, t])))

const cited = computed(() => {
  const focus = new Set(props.focusNodes || [])
  return new Set((result.value?.chunks || [])
    .filter(c => focus.has(c.node_id) || (c.parent_id !== null && focus.has(c.parent_id))
      || (c.row_node_id !== undefined && focus.has(c.row_node_id)))
    .map(c => c.ordinal))
})
const activeId = computed(() => hovered.value[0] ?? pinned.value)
const active = computed(() => result.value?.chunks.find(c => c.ordinal === activeId.value))
const choices = computed(() => hovered.value.length ? hovered.value : pinnedGroup.value)
const staff = computed(() => result.value?.removed_line_count !== undefined)
const groups = computed(() => {
  const chunks = result.value?.chunks || []
  return {
    unlocated: chunks.filter(c => !c.regions.length).map(c => c.ordinal),
    excluded: chunks.filter(c => c.excluded && !c.form_template).map(c => c.ordinal),
    problem: chunks.filter(c => c.mark?.problem).map(c => c.ordinal),
  }
})
const byOrdinal = computed(() => new Map((result.value?.chunks || []).map(c => [c.ordinal, c])))
const sequence = computed(() => browsing.value ? groups.value[browsing.value] : (result.value?.chunks || []).map(c => c.ordinal))
const position = computed(() => activeId.value === null ? -1 : sequence.value.indexOf(activeId.value))
const activePath = computed(() => {
  const chunk = active.value
  if (!chunk) return ''
  const path = [chunk.source.chapter, chunk.source.article].filter(Boolean).join(' › ') || chunk.title
  const row = chunk.row !== undefined ? ` · 表格第 ${chunk.row} 行` : ''
  return `${path}${row} · 第 ${chunk.pages.join('、')} 页`
})
/** 被引用的片段，按页码先后排列，供引用位置条使用。 */
const citedChunks = computed(() => (result.value?.chunks || []).filter(c => cited.value.has(c.ordinal))
  .sort((a, b) => (a.pages[0] ?? 0) - (b.pages[0] ?? 0) || a.ordinal - b.ordinal))
/** 引用位置条上当前选中的片段；未能在页面上标出的片段在条下显示文字。 */
const citedPick = ref<number | null>(null)
const citedPicked = computed(() => citedChunks.value.find(c => c.ordinal === citedPick.value))
/** 一处引用的简称：有条号用条号，否则取正文开头（过长由样式截断）。 */
function citedLabel(chunk: Chunk) {
  const name = chunk.source.article || chunk.body.replace(/\s+/g, '').slice(0, 24) || chunk.title
  return chunk.row !== undefined ? `${name} · 表格第 ${chunk.row} 行` : name
}
function pickCited(chunk: Chunk) {
  citedPick.value = chunk.ordinal
  scrollToRegion(chunk.regions[0], chunk.pages[0]!)
}
const pageRegions = computed(() => {
  const grouped: Record<number, (Region & { ordinal: number })[]> = {}
  for (const chunk of result.value?.chunks || []) for (const rect of chunk.regions) {
    (grouped[rect.page] ??= []).push({ ...rect, ordinal: chunk.ordinal })
  }
  return grouped
})
let request: AbortController | undefined
let destroying: Promise<void> | undefined
let resizeObserver: ResizeObserver | undefined
let pageObserver: IntersectionObserver | undefined
let closed = false

function highlight(ordinal: number) {
  const isCited = cited.value.has(ordinal)
  const chunk = byOrdinal.value.get(ordinal)
  // 不参与检索：灰色斜纹；有问题：红框。
  const background = chunk?.excluded ? 'repeating-linear-gradient(45deg, #8a8f98 0 2px, transparent 2px 6px)'
    : isCited ? 'var(--primary)' : colors[ordinal % colors.length]
  let opacity: number
  if (activeId.value === ordinal) opacity = .55
  else if (cited.value.size) opacity = isCited ? .28 : .07
  else opacity = activeId.value === null ? .3 : .12
  if (chunk?.excluded) opacity = activeId.value === ordinal ? .6 : .35
  return { background, opacity, outline: chunk?.mark?.problem ? '2px solid var(--danger)' : undefined }
}
function sheetHeight(item: { width: number; height: number }) {
  return pageWidth.value * item.height / item.width
}
function fitWidth() {
  const area = scrollArea.value
  if (!area) return
  const style = getComputedStyle(area)
  const width = Math.min(900, Math.max(1, Math.floor(area.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight))))
  if (width === pageWidth.value) return
  const anchor = sheet(currentPage.value)
  const offset = anchor ? (area.scrollTop - anchor.offsetTop) / anchor.offsetHeight : 0
  pageWidth.value = width
  if (anchor && area.scrollTop > 0) void nextTick(() => {
    if (scrollArea.value === area) area.scrollTop = anchor.offsetTop + offset * anchor.offsetHeight
  })
}
function sheet(number: number) {
  return scrollArea.value?.querySelector<HTMLElement>(`[data-page="${number}"]`)
}
function jumpPage(value: number | undefined) {
  if (value) sheet(value)?.scrollIntoView({ block: 'start' })
}
function trackPage() {
  const area = scrollArea.value
  if (!area) return
  const line = area.scrollTop + area.clientHeight / 3
  for (const item of area.querySelectorAll<HTMLElement>('[data-page]')) {
    if (item.offsetTop + item.offsetHeight > line) { currentPage.value = Number(item.dataset.page); return }
  }
}
function selectChunk(id: number) {
  const chunk = result.value?.chunks.find(c => c.ordinal === id)
  if (!chunk) return
  pinnedGroup.value = [id]; pinned.value = id; hovered.value = []
  scrollToRegion(chunk.regions[0], chunk.pages[0]!)
}
function scrollToRegion(region: Region | undefined, fallbackPage: number) {
  const target = sheet(region?.page ?? fallbackPage)
  if (!target || !scrollArea.value) return
  const offset = region ? region.y * target.offsetHeight - 80 : 0
  scrollArea.value.scrollTo({ top: target.offsetTop + Math.max(0, offset) })
}
function hits(event: MouseEvent, number: number) {
  const bounds = (event.currentTarget as HTMLElement).getBoundingClientRect()
  const x = (event.clientX - bounds.left) / bounds.width
  const y = (event.clientY - bounds.top) / bounds.height
  return [...new Set((pageRegions.value[number] || []).filter(r =>
    x >= r.x && x <= r.x + r.width && y >= r.y && y <= r.y + r.height).map(r => r.ordinal))]
}
function step(delta: number) {
  const id = sequence.value[position.value + delta]
  if (id !== undefined) selectChunk(id)
}
function toggleGroup(group: Group) {
  browsing.value = browsing.value === group ? null : group
  if (browsing.value) selectChunk(groups.value[group][0]!)
}
async function saveMark(change: { excluded?: boolean; problem?: boolean; note?: string }) {
  const chunk = active.value
  if (!chunk || !result.value) return
  const current = { excluded: !!chunk.excluded, problem: !!chunk.mark?.problem, note: chunk.mark?.note ?? '' }
  saving.value = true
  try {
    const mark = await api<Mark>(`/documents/${props.documentId}/chunks/${chunk.ordinal}/mark`, {
      method: 'PUT', body: JSON.stringify({ ...current, ...change }),
    })
    chunk.mark = mark; chunk.excluded = mark.excluded
    noteDraft.value = mark.note; history.value = undefined
    triggerRef(result)
    emit('marked')
    // 翻看的这一类里已经没有当前片段时，退出逐个翻看。
    if (browsing.value && !groups.value[browsing.value].length) browsing.value = null
  } catch (cause) {
    if (!isAbortError(cause)) ElMessage.error(cause instanceof Error ? cause.message : '保存失败')
  } finally { saving.value = false }
}
async function loadHistory(event: Event) {
  const mark = active.value?.mark
  if (!(event.target as HTMLDetailsElement).open || !mark) return
  try { history.value = await api<MarkEvent[]>(`/chunk-marks/${mark.id}/events`) } catch (cause) {
    if (!isAbortError(cause)) ElMessage.error(cause instanceof Error ? cause.message : '读取记录失败')
  }
}
function openTemplate(template: FormTemplate | null) {
  editing.value = template
  templateOpen.value = true
}
/** 模板改动后重新取预览（片段的不参与检索随之变化），保持当前位置。 */
async function reloadPreview() {
  try {
    result.value = await api<Preview>(`/documents/${props.documentId}/chunk-preview`)
    emit('marked')
  } catch (cause) {
    if (!isAbortError(cause)) ElMessage.error(cause instanceof Error ? cause.message : '刷新失败')
  }
}
function pinAt(event: MouseEvent, number: number) {
  browsing.value = null
  pinnedGroup.value = hits(event, number)
  pinned.value = pinnedGroup.value[0] ?? null
  hovered.value = []
}
function switchOverlap(id: number) { pinned.value = id; hovered.value = [] }
function reportError(cause: unknown) {
  if (!closed && !isAbortError(cause)) error.value = cause instanceof Error ? cause.message : 'PDF 渲染失败，请重试'
}

/** 定位到要看的位置：有被引用片段时固定第一个并滚到它，否则滚到指定页。 */
function reveal() {
  if (!result.value) return
  if (props.ordinal !== undefined && byOrdinal.value.has(props.ordinal)) {
    mode.value = 'chunks'
    selectChunk(props.ordinal)
    return
  }
  const page = props.page ?? 1
  const chunks = result.value.chunks.filter(c => cited.value.has(c.ordinal))
  const chunk = chunks.find(c => c.pages.includes(page)) ?? chunks[0]
  hovered.value = []
  if (!chunk) {
    pinned.value = null; pinnedGroup.value = []; citedPick.value = null
    scrollToRegion(undefined, page)
    return
  }
  if (!props.citing) mode.value = 'chunks'
  citedPick.value = chunk.ordinal
  pinned.value = chunk.ordinal; pinnedGroup.value = [chunk.ordinal]
  scrollToRegion(chunk.regions.find(r => r.page === page) ?? chunk.regions[0], page)
}

async function load() {
  loading.value = true; error.value = ''; result.value = undefined
  hovered.value = []; pinned.value = null; pinnedGroup.value = []; rendered.value = new Set(); browsing.value = null
  request?.abort()
  request = new AbortController()
  const signal = AbortSignal.any([request.signal, sessionSignal()])
  for (const item of pdfPages.value) item.cancel()
  try {
    await destroying
    // 等待旧任务销毁期间又切换或退出时不再创建：已中止的信号不会再触发下面的销毁监听。
    signal.throwIfAborted()
    const task = getDocument({
      url: `/api/documents/${props.documentId}/file`,
      cMapUrl: '/pdfjs/cmaps/', cMapPacked: true,
      standardFontDataUrl: '/pdfjs/standard_fonts/', wasmUrl: '/pdfjs/wasm/',
    })
    pdf.value = task
    // PDF.js 自行发起分段请求；销毁加载任务会取消其网络请求及渲染。
    signal.addEventListener('abort', () => {
      destroying = task.destroy().catch(reportError)
    }, { once: true })
    const [data] = await Promise.all([
      api<Preview>(`/documents/${props.documentId}/chunk-preview`, { signal }),
      task.promise,
    ])
    // task.promise 不受信号约束，中止后仍可能完成。
    signal.throwIfAborted()
    result.value = data
    emit('loaded', data.document)
    await nextTick()
    fitWidth()
    resizeObserver?.disconnect()
    resizeObserver = new ResizeObserver(fitWidth)
    pageObserver?.disconnect()
    pageObserver = new IntersectionObserver(entries => {
      const visible = entries.filter(e => e.isIntersecting).map(e => Number((e.target as HTMLElement).dataset.page))
      if (visible.some(n => !rendered.value.has(n))) rendered.value = new Set([...rendered.value, ...visible])
    }, { root: scrollArea.value, rootMargin: '800px 0px' })
    if (scrollArea.value) {
      resizeObserver.observe(scrollArea.value)
      for (const item of scrollArea.value.querySelectorAll('[data-page]')) pageObserver.observe(item)
    }
    await nextTick()
    reveal()
    trackPage()
  } catch (cause) {
    if (!signal.aborted) reportError(cause)
  } finally { if (!signal.aborted) loading.value = false }
}

watch(() => props.documentId, load, { immediate: true })
watch(activeId, () => { noteDraft.value = active.value?.mark?.note ?? ''; history.value = undefined })
watch(() => [props.page, (props.focusNodes || []).join(), props.ordinal], reveal)
onBeforeUnmount(() => {
  closed = true; request?.abort(); resizeObserver?.disconnect(); pageObserver?.disconnect()
  for (const item of pdfPages.value) item.cancel()
})
</script>

<template>
  <div class="reader" :class="{ stacked, citing }">
    <div v-if="citing && result" class="cite-bar">
      <div class="cite-chips">
      <template v-if="mode !== 'chunks'">
        <template v-if="citedChunks.length">
          <span class="cite-count">引用 {{ citedChunks.length }} 处</span>
          <button
            v-for="chunk in citedChunks" :key="chunk.ordinal" class="cite-chip" :class="{ on: citedPick === chunk.ordinal, unlocated: !chunk.regions.length }"
            :title="`${citedLabel(chunk)}（第 ${chunk.pages.join('、')} 页）`" @click="pickCited(chunk)"
          >
            <span class="cite-name">{{ citedLabel(chunk) }}</span><span class="cite-page">P{{ chunk.pages[0] }}</span>
          </button>
        </template>
        <span v-else class="cite-count">引用在第 {{ page ?? 1 }} 页</span>
      </template>
      <span v-else class="cite-count">切分预览</span>
      </div>
      <button v-if="staff" class="cite-switch" @click="mode = mode === 'chunks' ? 'cited' : 'chunks'">{{ mode === 'chunks' ? '返回原文' : '切分预览' }}</button>
    </div>
    <div v-if="citing && mode !== 'chunks' && citedPicked && !citedPicked.regions.length" class="cite-quote">
      <span>这段未能在页面上标出，原文如下（第 {{ citedPicked.pages.join('、') }} 页）：</span>
      <p>{{ citedPicked.body }}</p>
    </div>
    <div v-if="!citing" class="tools">
      <div class="segmented" role="tablist" aria-label="显示模式">
        <button role="tab" :aria-selected="mode === 'chunks'" :class="{ on: mode === 'chunks' }" @click="mode = 'chunks'">切分预览</button>
        <button role="tab" :aria-selected="mode === 'pdf'" :class="{ on: mode === 'pdf' }" @click="mode = 'pdf'">原文</button>
      </div>
      <template v-if="mode === 'chunks' && result">
        <template v-for="(label, group) in groupLabels" :key="group">
          <el-button
            v-if="groups[group].length" size="small" :type="browsing === group ? 'primary' : 'default'"
            :aria-pressed="browsing === group" @click="toggleGroup(group)"
          >{{ label }} {{ groups[group].length }}</el-button>
        </template>
      </template>
      <el-button v-if="staff && mode === 'chunks'" size="small" @click="openTemplate(null)">标为填表模板</el-button>
      <span class="grow"></span>
      <template v-if="result">
        <span class="page-nav">
          第
          <el-input-number v-model="currentPage" :min="1" :max="result.pages.length" :precision="0" :controls="false" size="small" aria-label="PDF 页码" @change="jumpPage" />
          / {{ result.pages.length }} 页
        </span>
        <el-button v-if="!stacked" size="small" @click="fitWidth">适应宽度</el-button>
      </template>
    </div>
    <div v-if="error" class="failure">
      <el-alert :title="error" type="error" :closable="false" /><el-button :disabled="loading" @click="load">重试</el-button>
    </div>
    <div v-loading="loading" element-loading-text="正在加载原文…" class="body">
      <template v-if="result && pdf">
        <div ref="scrollArea" class="pages" @scroll.passive="trackPage">
          <div
            v-for="item in result.pages" :key="item.number" :data-page="item.number" class="sheet"
            :style="{ width: `${pageWidth}px`, height: `${sheetHeight(item)}px` }"
          >
            <button v-if="staff && templateAt.get(item.number)" class="template-tag" @click="openTemplate(templateAt.get(item.number)!)">
              填表模板：{{ templateAt.get(item.number)!.name }}<template v-if="templateAt.get(item.number)!.last_page > item.number">（至第 {{ templateAt.get(item.number)!.last_page }} 页）</template> · 修改
            </button>
            <VuePDF v-if="rendered.has(item.number)" ref="pdfPages" :pdf="pdf" :page="item.number" :width="pageWidth" :auto-destroy="false" @error="reportError">
              <template #overlay="{ width, height }">
                <div v-if="mode === 'cited' && width && height" class="overlay passive" :style="{ width: `${width}px`, height: `${height}px` }">
                  <span
                    v-for="(rect, index) in (pageRegions[item.number] || []).filter(r => cited.has(r.ordinal))" :key="index"
                    class="mark cited-mark" :class="{ on: citedPick === rect.ordinal }"
                    :style="{ left: `${rect.x * 100}%`, top: `${rect.y * 100}%`, width: `${rect.width * 100}%`, height: `${rect.height * 100}%` }"
                  />
                </div>
                <div
                  v-else-if="mode === 'chunks' && width && height" class="overlay" :style="{ width: `${width}px`, height: `${height}px` }"
                  @mousemove="hovered = hits($event, item.number)" @mouseleave="hovered = []" @click="pinAt($event, item.number)"
                >
                  <span
                    v-for="(rect, index) in pageRegions[item.number] || []" :key="index" class="mark" :data-chunk="rect.ordinal"
                    :style="{ left: `${rect.x * 100}%`, top: `${rect.y * 100}%`, width: `${rect.width * 100}%`, height: `${rect.height * 100}%`, ...highlight(rect.ordinal) }"
                  />
                </div>
              </template>
            </VuePDF>
          </div>
        </div>
        <span v-if="citing && mode !== 'chunks'" class="page-pill">{{ currentPage }} / {{ result.pages.length }}</span>
        <aside v-if="mode === 'chunks'" class="detail">
          <div v-if="choices.length > 1" class="overlap">
            <span>此处属于多个片段：</span>
            <el-button v-for="id in choices" :key="id" size="small" :type="activeId === id ? 'primary' : 'default'" @click="switchOverlap(id)">{{ id + 1 }}</el-button>
          </div>
          <template v-if="active">
            <div class="detail-head">
              <strong>{{ cited.has(active.ordinal) ? '被引用片段' : `片段 ${active.ordinal + 1}` }}</strong>
              <span class="source-type" :class="{ scanned: active.scanned }">{{ active.scanned ? '扫描' : '文本' }}</span>
              <span v-if="active.form_template" class="state excluded">填表模板页</span>
              <span v-else-if="active.excluded" class="state excluded">不参与检索</span>
              <span v-if="active.mark?.problem" class="state problem">有问题</span>
              <span v-if="browsing && position >= 0" class="pill">{{ position + 1 }}/{{ sequence.length }}</span>
              <span class="grow"></span>
              <el-button size="small" text :disabled="position <= 0" aria-label="上一片段" @click="step(-1)">‹</el-button>
              <el-button size="small" text :disabled="position < 0 || position === sequence.length - 1" aria-label="下一片段" @click="step(1)">›</el-button>
            </div>
            <div class="path">{{ activePath }}</div>
            <div v-if="active.context" class="context">{{ active.context }}</div>
            <pre class="content">{{ active.body }}</pre>
            <div v-if="staff" class="marking">
              <div class="actions">
                <el-button v-if="!active.form_template" size="small" :loading="saving" @click="saveMark({ excluded: !active.excluded })">{{ active.excluded ? '恢复参与检索' : '不参与检索' }}</el-button>
                <el-button size="small" :loading="saving" :type="active.mark?.problem ? 'default' : 'danger'" plain @click="saveMark({ problem: !active.mark?.problem })">{{ active.mark?.problem ? '取消有问题' : '标记有问题' }}</el-button>
              </div>
              <p v-if="active.form_template" class="meta">这段在填表模板页上，不参与检索；撤销模板后恢复。</p>
              <template v-if="active.mark && (active.mark.problem || active.mark.excluded || active.mark.note)">
                <el-input v-model="noteDraft" type="textarea" :autosize="{ minRows: 1, maxRows: 4 }" maxlength="500" placeholder="说明（可选），如：页眉混入正文" />
                <div class="actions">
                  <el-button v-if="noteDraft.trim() !== active.mark.note" size="small" type="primary" :loading="saving" @click="saveMark({ note: noteDraft })">保存说明</el-button>
                  <span class="meta">{{ active.mark.updated_by }} · {{ new Date(active.mark.updated_at).toLocaleString('zh-CN') }}</span>
                </div>
              </template>
              <details v-if="active.mark" @toggle="loadHistory">
                <summary>操作记录</summary>
                <p v-for="(item, index) in history || []" :key="index" class="meta">
                  {{ new Date(item.created_at).toLocaleString('zh-CN') }} · {{ item.actor }} · {{ item.action }}<template v-if="item.note">：{{ item.note }}</template>
                </p>
              </details>
            </div>
            <details v-if="active.token_count !== undefined" class="diagnostics">
              <summary class="diagnostics-title">诊断信息</summary>
              <dl>
                <dt>片段</dt><dd>#{{ active.ordinal + 1 }} · {{ active.token_count }} tokens</dd>
                <dt>阅读边界</dt><dd>{{ active.boundary_status === 'confirmed' ? '已确认' : '未确认' }}</dd>
                <dt>高亮定位</dt><dd>{{ statusLabels[active.location_status!] }}</dd>
                <template v-if="result.removed_line_count !== undefined"><dt>排除块</dt><dd>本文件 {{ result.removed_line_count }} 个页边、脚注、目录或落款块</dd></template>
              </dl>
            </details>
          </template>
          <p v-else-if="result.chunks.length" class="note">
            <el-button size="small" text type="primary" @click="selectChunk(0)">从第一个片段开始</el-button>
          </p>
        </aside>
      </template>
    </div>
    <FormTemplateDialog
      v-if="result && staff" v-model="templateOpen" :document-id="documentId" :page-count="result.pages.length"
      :page="currentPage" :template="editing" @changed="reloadPreview"
    />
  </div>
</template>

<style scoped>
.reader { flex: 1; min-width: 0; min-height: 0; display: flex; flex-direction: column; background: var(--bg); color: var(--text); font-size: var(--fs-s); }
.tools { flex-shrink: 0; display: flex; align-items: center; flex-wrap: wrap; gap: 8px; padding: 8px 16px; background: var(--surface); border-bottom: 1px solid var(--border); color: var(--text-2); }
.tools .el-input-number { width: 52px; }
/* 页码一组不拆行：窄屏工具栏换行时“第 1 / 3 页”保持在同一行。 */
.page-nav { display: inline-flex; align-items: center; gap: 8px; white-space: nowrap; }
.grow { flex: 1; }
.failure { display: flex; gap: 12px; padding: 12px 16px; }
.body { flex: 1; min-height: 0; display: flex; }
.stacked .body { flex-direction: column; }
.pages { position: relative; flex: 1; min-width: 0; min-height: 0; overflow: auto; padding: 20px; overflow-anchor: none; }
.sheet { position: relative; margin: 0 auto 16px; background: var(--paper); box-shadow: 0 1px 3px rgba(0, 0, 0, .12); }
.overlay { position: absolute; top: 0; left: 0; cursor: pointer; }
.mark { position: absolute; pointer-events: none; mix-blend-mode: multiply; }
/* 聊天证据栏：原文上只用荧光笔样式标出被引用处，其余保持干净。 */
.overlay.passive { pointer-events: none; cursor: default; }
.cited-mark { background: var(--cite-mark); opacity: .55; border-radius: 2px; transition: opacity .2s; }
.cited-mark.on { opacity: .8; }
.citing .body { position: relative; }
.citing .pages { padding: 16px 16px 40px; }
.citing .sheet { border-radius: 2px; box-shadow: 0 1px 2px rgba(31, 42, 55, .08), 0 6px 20px rgba(31, 42, 55, .08); }
.cite-bar { flex-shrink: 0; display: flex; align-items: flex-start; gap: 8px; padding: 8px 16px; background: var(--surface); border-bottom: 1px solid var(--border); }
.cite-chips { flex: 1; min-width: 0; display: flex; align-items: center; flex-wrap: wrap; gap: 6px; }
.cite-count { color: var(--text-3); font-size: var(--fs-xs); margin-right: 2px; white-space: nowrap; }
.cite-chip { display: inline-flex; align-items: center; gap: 6px; max-width: min(200px, 100%); height: 26px; padding: 0 8px 0 10px; border: 1px solid var(--border); border-radius: 13px; background: var(--surface); color: var(--text-2); font-size: var(--fs-xs); cursor: pointer; }
.cite-chip:hover { border-color: var(--border-strong); color: var(--text); }
.cite-chip.on { border-color: var(--cite-mark-strong); background: var(--cite-mark-soft); color: var(--text); }
.cite-chip.unlocated { border-style: dashed; }
.cite-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.cite-page { flex-shrink: 0; color: var(--text-3); }
.cite-switch { flex-shrink: 0; border: 0; background: none; padding: 0 4px; line-height: 26px; white-space: nowrap; color: var(--text-3); font-size: var(--fs-xs); cursor: pointer; }
.cite-switch:hover { color: var(--primary); }
.cite-quote { flex-shrink: 0; max-height: 30%; overflow: auto; padding: 10px 16px; background: var(--cite-mark-soft); border-bottom: 1px solid var(--border); color: var(--text-3); font-size: var(--fs-xs); }
.cite-quote p { margin: 4px 0 0; color: var(--text); font-size: var(--fs-s); line-height: 1.8; white-space: pre-wrap; }
.page-pill { position: absolute; right: 24px; bottom: 12px; padding: 2px 10px; border-radius: 11px; background: rgba(31, 42, 55, .62); color: #fff; font-size: var(--fs-xs); line-height: 20px; pointer-events: none; }
.detail { width: 320px; flex-shrink: 0; overflow: auto; padding: 14px 16px; background: var(--surface); border-left: 1px solid var(--border); line-height: 1.7; }
.stacked .detail { width: auto; max-height: 38%; border-left: 0; border-top: 1px solid var(--border); }
.detail-head { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; margin-bottom: 8px; }
.detail-head strong { font-size: var(--fs); font-weight: 600; }
.detail-head .el-button { margin: 0; padding: 0 8px; font-size: var(--fs-l); }
.pill { display: inline-flex; align-items: center; min-width: 0; min-height: 22px; padding: 2px 8px; border-radius: var(--radius-s); background: var(--sidebar); color: var(--text-2); font-size: var(--fs-xs); line-height: 1.5; overflow-wrap: anywhere; }
.path { margin-bottom: 8px; color: var(--text-3); font-size: var(--fs-xs); overflow-wrap: anywhere; }
.context { margin-bottom: 6px; padding: 0 0 0 10px; border-left: 3px solid var(--border-strong); color: var(--text-2); white-space: pre-wrap; overflow-wrap: anywhere; }
.source-type { padding: 0 6px; border: 1px solid var(--border-strong); border-radius: var(--radius-s); color: var(--text-2); font-size: var(--fs-xs); line-height: 20px; }
.source-type.scanned { border-color: var(--warn); color: var(--warn); }
.content { margin: 0 0 12px; padding: 12px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--surface-2); font: inherit; line-height: 1.8; white-space: pre-wrap; overflow-wrap: anywhere; }
.stacked .content { max-height: 9em; overflow: auto; }
.reader { container: document-reader / inline-size; }
@container document-reader (max-width: 720px) {
  .body { flex-direction: column; }
  .detail { width: auto; max-height: 38%; border-left: 0; border-top: 1px solid var(--border); }
}
.note { margin: 0 0 10px; color: var(--text-3); }
.overlap { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; margin-bottom: 10px; color: var(--text-2); }
.overlap .el-button { margin: 0; }
.diagnostics { padding: 12px; border: 1px dashed var(--border-strong); border-radius: var(--radius); font-size: var(--fs-xs); }
.diagnostics-title { color: var(--text-3); cursor: pointer; }
.diagnostics[open] .diagnostics-title { margin-bottom: 8px; }
.state { padding: 0 6px; border-radius: var(--radius-s); font-size: var(--fs-xs); line-height: 22px; }
.state.excluded { background: var(--sidebar); color: var(--text-2); }
.state.problem { background: var(--danger); color: #fff; }
.marking { display: flex; flex-direction: column; gap: 8px; margin-bottom: 12px; }
.marking .actions { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.marking .actions .el-button { margin: 0; }
.marking summary { color: var(--text-3); font-size: var(--fs-xs); cursor: pointer; }
.meta { margin: 4px 0 0; color: var(--text-3); font-size: var(--fs-xs); }
.template-tag { position: absolute; top: 6px; left: 6px; z-index: 2; padding: 2px 8px; border: 1px solid var(--primary); border-radius: var(--radius-s); background: var(--surface); color: var(--primary); font-size: var(--fs-xs); cursor: pointer; }
.diagnostics dl { display: grid; grid-template-columns: 64px 1fr; gap: 6px 10px; margin: 0; color: var(--text-2); }
.diagnostics dt { color: var(--text-3); }
.diagnostics dd { margin: 0; }
</style>
