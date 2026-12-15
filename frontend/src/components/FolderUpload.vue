<script setup lang="ts">
/**
 * 制度上传：选文件或整个文件夹 → 浏览器预检页数 → 勾选 → 逐份上传 → 后台逐份解析。
 * 文件夹按原有层级放进目标目录下（同名目录合并）；上传记录存在服务端，重启后仍在。
 * 上一批还没解析完又开始新的一批时，后台按先后顺序排队解析，这里同时跟踪所有未结束的批次。
 * 在知识库里选中重建索引也是一批（kind 为 reindex），排在同一个解析队列里，进度在这里一起显示。
 */
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import { ElNotification, type TreeInstance } from 'element-plus'
import { api } from '../api'
import { guard, showError } from '../feedback'
import { checkPdf, eachLimited } from '../pdfCheck'

const props = defineProps<{
  /** 放入的目录，null 为根目录；label 为其完整路径。 */
  folderId: string | null
  folderLabel: string
  disabled?: boolean
}>()
const emit = defineEmits<{ changed: []; open: [id: string] }>()

interface Limits { max_pages: number; max_file_bytes: number; max_batch_files: number }
/**
 * status：checking 检查中、ok 可上传、pages 超过页数上限、large 超过大小、encrypted 加密、broken 无法打开、
 * existing 内容已在库中、repeat 与清单里前面一份内容相同。note 为已有位置或相同的那份。
 */
interface Entry { path: string; file: File; pages: number; digest: string; note: string; status: 'checking' | 'ok' | 'pages' | 'large' | 'encrypted' | 'broken' | 'existing' | 'repeat' }
interface TreeNode { key: string; label: string; entry?: Entry; children?: TreeNode[] }
export interface BatchItem { id: string; path: string; status: 'waiting' | 'queued' | 'parsing' | 'done' | 'skipped' | 'failed'; message: string; document_id: string | null }
export interface Batch { id: string; kind: 'upload' | 'reindex'; created_at: string; items: BatchItem[]; total: number; waiting: number; queued: number; parsing: number; done: number; skipped: number; failed: number; finished: boolean }

const PROBLEM = { checking: '检查中', ok: '', pages: '超过页数上限', large: '超过 20 MB', encrypted: '加密文件', broken: '无法打开', existing: '已在库中', repeat: '内容重复' }
const STATUS = { waiting: '未上传', queued: '排队中', parsing: '解析中', done: '已入库', skipped: '已在库中', failed: '失败' }
function statusLabel(item: Batch, row: BatchItem) { return item.kind === 'reindex' && row.status === 'done' ? '已重建' : STATUS[row.status] }
const STATUS_TYPE = { waiting: 'info', queued: 'info', parsing: 'warning', done: 'success', skipped: 'info', failed: 'danger' } as const

const folderInput = ref<HTMLInputElement>()
const fileInput = ref<HTMLInputElement>()
const tree = ref<TreeInstance>()
const limits = ref<Limits | null>(null)
const entries = ref<Entry[]>([])
const ignored = ref<string[]>([])
/** 本次的页数上限，可临时调整，但不超过服务端配置。 */
const limit = ref(100)
const pickOpen = ref(false)
const checked = ref(0)
const checkedPages = ref(0)
const sending = ref(false)
const sent = ref(0)
const sendTotal = ref(0)
/** 跟踪的批次，先后顺序：所有未结束的批次，以及本页开始过的批次；都结束后保留最近一次的结果。 */
const batches = ref<Batch[]>([])
/** 正在从浏览器上传文件的批次。 */
const sendingId = ref('')
const batchOpen = ref(false)
let pollTimer: ReturnType<typeof setTimeout> | undefined

/** 读页数和查重都完成前为真。 */
const inspecting = ref(false)
const checking = computed(() => inspecting.value || entries.value.some(entry => entry.status === 'checking'))
const DUPLICATE = ['existing', 'repeat']
const duplicates = computed(() => entries.value.filter(entry => DUPLICATE.includes(entry.status)).length)
const filtered = computed(() => entries.value.filter(entry => !['ok', 'checking', ...DUPLICATE].includes(entry.status)).length)
const nodes = computed(() => buildTree(entries.value))
const KEYS = ['total', 'waiting', 'queued', 'parsing', 'done', 'skipped', 'failed'] as const
/** 跟踪批次的合计份数。 */
const sum = computed(() => Object.fromEntries(KEYS.map(key => [key, batches.value.reduce((total, item) => total + item[key], 0)])) as Record<typeof KEYS[number], number>)
const finished = computed(() => batches.value.every(item => item.finished))
const dialogTitle = computed(() => {
  const kinds = new Set(batches.value.map(item => item.kind))
  return kinds.size > 1 ? '上传和重建索引进度' : kinds.has('reindex') ? '重建索引进度' : '上传结果'
})

onMounted(() => { folderInput.value!.webkitdirectory = true; void guard(loadBatches) })
onUnmounted(() => clearTimeout(pollTimer))

async function ensureLimits() {
  if (!limits.value) {
    limits.value = await api<Limits>('/upload-settings')
    limit.value = limits.value.max_pages
  }
  return limits.value
}

/** 跳过的文件：隐藏文件、Office 临时文件和非 PDF。 */
function skip(path: string) {
  const name = path.split('/').pop()!
  return name.startsWith('.') || name.startsWith('~$') || !name.toLowerCase().endsWith('.pdf')
}

async function picked(event: Event) {
  const input = event.target as HTMLInputElement
  const files = [...(input.files || [])]
  if (!files.length) return
  try {
    const { max_file_bytes } = await ensureLimits()
    limit.value = limits.value!.max_pages
    const all = files.map(file => ({ file, path: file.webkitRelativePath || file.name }))
    ignored.value = all.filter(item => skip(item.path)).map(item => item.path)
    entries.value = all.filter(item => !skip(item.path))
      .sort((a, b) => a.path.localeCompare(b.path, 'zh-CN'))
      .map(({ file, path }) => ({ file, path, pages: 0, digest: '', note: '', status: file.size > max_file_bytes ? 'large' : 'checking' }))
    pickOpen.value = true
    inspecting.value = true
    await eachLimited(entries.value.filter(entry => entry.status === 'checking'), 4, async entry => {
      // 读不了的文件（如选择后被移动、无权限）同样记为无法打开。
      const result = await checkPdf(entry.file).catch(() => ({ digest: '', problem: 'broken' as const }))
      entry.digest = result.digest
      if ('problem' in result) entry.status = result.problem
      else Object.assign(entry, { pages: result.pages, status: result.pages > limit.value ? 'pages' : 'ok' })
    })
    await markDuplicates()
    await nextTick()
    tree.value?.setCheckedKeys(entries.value.filter(entry => entry.status === 'ok').map(entry => entry.path))
    count()
  } catch (error) { showError(error) }
  finally { inspecting.value = false }
}

/** 按内容查重：库里已有的写出位置，清单里内容相同的只留第一份；都不可勾选。上传后服务端还会再判一次。 */
async function markDuplicates() {
  const readable = entries.value.filter(entry => entry.status === 'ok' || entry.status === 'pages')
  const existing = await api<Record<string, string>>('/documents/existing', {
    method: 'POST', body: JSON.stringify({ sha256: [...new Set(readable.map(entry => entry.digest))] }),
  })
  const first = new Map<string, string>()
  for (const entry of readable) {
    if (existing[entry.digest]) Object.assign(entry, { status: 'existing', note: existing[entry.digest] })
    else if (first.has(entry.digest)) Object.assign(entry, { status: 'repeat', note: first.get(entry.digest) })
    else first.set(entry.digest, entry.path)
  }
}

/** 调整本次上限：新进入上限的自动勾上，超出的取消勾选。 */
watch(limit, (value, old) => {
  if (!pickOpen.value || checking.value) return
  const keys = new Set(tree.value!.getCheckedKeys(true) as string[])
  for (const entry of entries.value) {
    if (entry.status !== 'ok' && entry.status !== 'pages') continue
    entry.status = entry.pages > value ? 'pages' : 'ok'
    if (entry.status === 'pages') keys.delete(entry.path)
    else if (entry.pages > old) keys.add(entry.path)
  }
  tree.value!.setCheckedKeys([...keys])
  count()
})

function size(bytes: number) {
  return bytes < 1048576 ? `${Math.max(1, Math.round(bytes / 1024))} KB` : `${(bytes / 1048576).toFixed(1)} MB`
}

function buildTree(list: Entry[]) {
  const root: TreeNode[] = []
  const dirs = new Map<string, TreeNode>()
  for (const entry of list) {
    const parts = entry.path.split('/')
    let level = root
    parts.slice(0, -1).forEach((name, index) => {
      const key = 'dir:' + parts.slice(0, index + 1).join('/')
      let dir = dirs.get(key)
      if (!dir) { dir = { key, label: name, children: [] }; dirs.set(key, dir); level.push(dir) }
      level = dir.children!
    })
    level.push({ key: entry.path, label: parts.at(-1)!, entry })
  }
  return root
}

function selected() {
  const keys = new Set(tree.value?.getCheckedKeys(true) as string[] || [])
  return entries.value.filter(entry => entry.status === 'ok' && keys.has(entry.path))
}
function count() {
  const list = selected()
  checked.value = list.length
  checkedPages.value = list.reduce((sum, entry) => sum + entry.pages, 0)
}

/** 先登记清单（服务端建好目录），再逐份上传，两份并发。 */
async function start() {
  const list = selected()
  if (list.length > limits.value!.max_batch_files) {
    showError(new Error(`一次最多上传 ${limits.value!.max_batch_files} 份，请分批选择`)); return
  }
  sending.value = true
  try {
    const created = await api<Batch>('/document-batches', {
      method: 'POST', body: JSON.stringify({ folder_id: props.folderId, paths: list.map(entry => entry.path) }),
    })
    batches.value = [...batches.value.filter(item => !item.finished), created]
    sendingId.value = created.id
    pickOpen.value = false
    batchOpen.value = true
    sent.value = 0; sendTotal.value = list.length
    emit('changed')
    follow()
    await eachLimited(created.items.map((item, index) => ({ item, entry: list[index]! })), 2, async ({ item, entry }) => {
      if (item.status !== 'waiting') { sent.value++; return }
      const data = new FormData()
      data.append('file', entry.file)
      try {
        await api(`/document-batches/${created.id}/items/${item.id}`, { method: 'PUT', body: data })
      } catch (error) { showError(error) }
      sent.value++
    })
  } catch (error) { showError(error) }
  finally { sending.value = false; sendingId.value = '' }
}

/** 轮询未结束的批次：有新文件入库时刷新列表，每批全部结束后各提示一次结果。 */
function follow() {
  clearTimeout(pollTimer)
  if (batches.value.every(item => item.finished && item.id !== sendingId.value)) return
  pollTimer = setTimeout(async () => {
    try {
      const active = batches.value.filter(item => !item.finished || item.id === sendingId.value)
      const fresh = await Promise.all(active.map(item => api<Batch>(`/document-batches/${item.id}`)))
      for (const next of fresh) {
        const index = batches.value.findIndex(item => item.id === next.id)
        if (index < 0) continue
        const current = batches.value[index]!
        batches.value[index] = next
        if (next.done !== current.done) emit('changed')
        if (next.finished && next.kind === 'reindex') {
          ElNotification({ title: '重建索引完成', message: `共 ${next.total} 份：重建 ${next.done} 份，失败 ${next.failed} 份`, type: next.failed ? 'warning' : 'success', duration: 0 })
        } else if (next.finished && next.id !== sendingId.value) {
          const text = `共 ${next.total} 份：入库 ${next.done} 份，已在库中 ${next.skipped} 份，失败 ${next.failed} 份` +
            (next.waiting ? `，未上传 ${next.waiting} 份` : '')
          ElNotification({ title: '上传解析完成', message: text, type: next.failed || next.waiting ? 'warning' : 'success', duration: 0 })
        }
      }
    } catch (error) { showError(error); return }
    follow()
  }, 2000)
}
async function retry(current: Batch) {
  await guard(async () => {
    const { count: again } = await api<{ count: number }>(`/document-batches/${current.id}/retry`, { method: 'POST' })
    if (!again) throw new Error('失败的文件原件已清理，请重新选择上传')
    const next = await api<Batch>(`/document-batches/${current.id}`)
    batches.value = batches.value.map(item => item.id === next.id ? next : item)
    follow()
  })
}
/** 打开页面时：跟踪所有未结束的批次（先后顺序），都结束了就显示最近一次。 */
async function loadBatches() {
  const all = await api<Batch[]>('/document-batches')
  const active = all.filter(item => !item.finished).reverse()
  batches.value = active.length ? active : all.slice(0, 1)
  follow()
}
function batchTime(item: Batch) {
  return new Date(item.created_at).toLocaleString('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' })
}

/** 打开选择框前清空上次的选择，重选同一文件夹也能触发；不在选完后清空，免得浏览器释放已选文件。 */
function pick(input: HTMLInputElement) { input.value = ''; input.click() }
/** 跟踪知识库里发起的重建索引批次，并打开明细。 */
function track(created: Batch) {
  batches.value = [...batches.value.filter(item => !item.finished), created]
  batchOpen.value = true
  follow()
}
defineExpose({ pickFolder: () => pick(folderInput.value!), pickFiles: () => pick(fileInput.value!), track })
</script>

<template>
  <input ref="folderInput" type="file" hidden @change="picked" />
  <input ref="fileInput" type="file" accept=".pdf,application/pdf" multiple hidden @change="picked" />
  <button v-if="batches.length" class="batch-bar" :class="{ busy: sending || !finished, bad: finished && !sending && (sum.failed || sum.waiting) }" @click="batchOpen = true">
    <template v-if="sending">正在上传 {{ sent }}/{{ sendTotal }}，已解析 {{ sum.done + sum.skipped + sum.failed }}/{{ sum.total }}<template v-if="batches.length > 1">（{{ batches.length }} 批）</template></template>
    <template v-else-if="!finished">后台{{ batches.some(item => item.kind === 'reindex' && !item.finished) ? '重建、' : '' }}解析中 {{ sum.done + sum.skipped + sum.failed }}/{{ sum.total }}<template v-if="batches.length > 1">（{{ batches.length }} 批）</template></template>
    <template v-else-if="batches.at(-1)!.kind === 'reindex'">上次重建索引：完成 {{ sum.done }} 份<template v-if="sum.failed">，失败 {{ sum.failed }} 份</template></template>
    <template v-else>上次上传：入库 {{ sum.done }} 份<template v-if="sum.failed">，失败 {{ sum.failed }} 份</template><template v-if="sum.waiting">，未上传 {{ sum.waiting }} 份</template></template>
    <span class="batch-link">查看明细</span>
  </button>

  <el-dialog v-model="pickOpen" title="选择要上传的制度" width="min(720px, 94vw)" :close-on-click-modal="false" @closed="entries = []">
    <div class="pick-head">
      <span>放入目录：<b>{{ folderLabel }}</b></span>
      <span class="limit">本次页数上限
        <el-input-number v-model="limit" size="small" :min="1" :max="limits?.max_pages || 200" :disabled="checking" controls-position="right" />
        页（配置上限 {{ limits?.max_pages }}）
      </span>
    </div>
    <p class="pick-summary">
      共 {{ entries.length }} 份 PDF<template v-if="checking">，正在读取页数并查重…</template><template v-else>，已选 {{ checked }} 份，合计 {{ checkedPages }} 页；已在库中或重复 {{ duplicates }} 份，不可上传 {{ filtered }} 份</template>
    </p>
    <el-tree
      ref="tree" class="pick-tree" :data="nodes" node-key="key" show-checkbox default-expand-all
      :props="{ label: 'label', children: 'children', disabled: (data: TreeNode) => !!data.entry && data.entry.status !== 'ok' }"
      @check="count"
    >
      <template #default="{ data }">
        <span class="pick-node">
          <span class="pick-name">{{ data.label }}</span>
          <template v-if="data.entry">
            <span class="pick-meta">{{ data.entry.status === 'checking' ? '…' : data.entry.pages ? `${data.entry.pages} 页` : '' }} · {{ size(data.entry.file.size) }}</span>
            <el-tooltip v-if="data.entry.note" :content="data.entry.status === 'existing' ? `库中位置：${data.entry.note}` : `与“${data.entry.note}”内容相同`" placement="top">
              <el-tag size="small" type="info">{{ PROBLEM[data.entry.status as Entry['status']] }}</el-tag>
            </el-tooltip>
            <el-tag v-else-if="PROBLEM[data.entry.status as Entry['status']]" size="small" :type="data.entry.status === 'checking' ? 'info' : 'warning'">{{ PROBLEM[data.entry.status as Entry['status']] }}</el-tag>
          </template>
        </span>
      </template>
    </el-tree>
    <details v-if="ignored.length" class="ignored">
      <summary>已忽略 {{ ignored.length }} 个非 PDF 或临时文件</summary>
      <div v-for="path in ignored" :key="path">{{ path }}</div>
    </details>
    <template #footer>
      <el-button @click="pickOpen = false">取消</el-button>
      <el-button type="primary" :disabled="checking || !checked || disabled" :loading="sending" @click="start">开始上传 {{ checked }} 份</el-button>
    </template>
  </el-dialog>

  <el-dialog v-if="batches.length" v-model="batchOpen" :title="dialogTitle" width="min(720px, 94vw)">
    <section v-for="(item, index) in batches" :key="item.id" class="batch-group">
      <h4 v-if="batches.length > 1" class="batch-title">第 {{ index + 1 }} 批{{ item.kind === 'reindex' ? '（重建索引）' : '' }} · {{ batchTime(item) }} 开始</h4>
      <p class="pick-summary">
        <template v-if="item.kind === 'reindex'">共 {{ item.total }} 份：已重建 {{ item.done }}，失败 {{ item.failed }}</template>
        <template v-else>共 {{ item.total }} 份：入库 {{ item.done }}，已在库中 {{ item.skipped }}，失败 {{ item.failed }}<template v-if="item.waiting">，未上传 {{ item.waiting }}</template></template>
        <template v-if="item.id === sendingId">。正在上传 {{ sent }}/{{ sendTotal }}，请保持页面打开</template>
        <template v-else-if="!item.finished && index > 0 && !batches[index - 1]!.finished">。排在上一批之后解析</template>
        <template v-else-if="!item.finished">。待解析 {{ item.queued + item.parsing }}，可关闭此窗口，解析在后台继续</template>
      </p>
      <el-table :data="item.items" max-height="440" size="small">
        <el-table-column label="文件" min-width="240">
          <template #default="{ row }">
            <el-link v-if="row.document_id" class="batch-file" type="primary" @click="emit('open', row.document_id); batchOpen = false">{{ row.path }}</el-link>
            <span v-else>{{ row.path }}</span>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="90">
          <template #default="{ row }"><el-tag :type="STATUS_TYPE[row.status as BatchItem['status']]" size="small">{{ statusLabel(item, row) }}</el-tag></template>
        </el-table-column>
        <el-table-column label="说明" prop="message" min-width="200" />
      </el-table>
      <div v-if="item.finished && item.id !== sendingId && item.failed" class="batch-retry">
        <el-button size="small" @click="retry(item)">{{ item.kind === 'reindex' ? '重试失败的制度' : '重试失败的文件' }}</el-button>
      </div>
    </section>
  </el-dialog>
</template>

<style scoped>
.batch-bar { display: flex; justify-content: space-between; gap: 8px; width: 100%; padding: 6px 10px; border: 1px solid var(--border); border-radius: 6px; background: transparent; color: var(--text-2); font-size: var(--fs-xs); cursor: pointer; text-align: left; }
.batch-bar.busy { color: var(--el-color-warning); }
.batch-bar.bad { color: var(--el-color-danger); }
.batch-link { color: var(--el-color-primary); white-space: nowrap; }
.batch-file { font-size: inherit; }
.batch-group + .batch-group { margin-top: 18px; }
.batch-title { margin: 0; font-size: var(--fs-s); }
.batch-retry { margin-top: 8px; text-align: right; }
.pick-head { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 8px; }
.limit { display: inline-flex; align-items: center; gap: 6px; color: var(--text-2); }
.limit .el-input-number { width: 100px; }
.pick-summary { margin: 10px 0; color: var(--text-2); }
.pick-tree { max-height: 46vh; overflow: auto; border: 1px solid var(--border); border-radius: 6px; padding: 4px 0; }
.pick-node { display: flex; align-items: center; gap: 8px; min-width: 0; flex: 1; padding-right: 8px; }
.pick-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.pick-meta { margin-left: auto; flex-shrink: 0; font-size: var(--fs-xs); color: var(--text-3); }
.ignored { margin-top: 10px; font-size: var(--fs-xs); color: var(--text-3); max-height: 120px; overflow: auto; }
.ignored summary { cursor: pointer; }
</style>
