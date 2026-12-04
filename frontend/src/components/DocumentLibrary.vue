<script setup lang="ts">
/** 知识库的制度页签：左侧制度列表，右侧阅读器（切分预览 / 原文）。 */
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { Document as DocumentIcon, Search, TopRight, Upload } from '@element-plus/icons-vue'
import { ElMessage, ElMessageBox, ElNotification } from 'element-plus'
import { api, sessionSignal, type Document } from '../api'
import { day } from '../experience'
import { guard, showError } from '../feedback'
import { loadWorkspace } from '../session'
import { useAuthStore } from '../stores/auth'
import { useChatStore } from '../stores/chat'
import { useLibraryStore } from '../stores/library'
import DocumentReader from './DocumentReader.vue'

const props = defineProps<{
  /** 当前打开的制度；为空时自动打开列表里的第一份。 */
  id?: string
  page?: number
}>()
const emit = defineEmits<{ select: [id?: string, page?: number] }>()
const auth = useAuthStore()
const chat = useChatStore()
const library = useLibraryStore()
/** 阅读器加载完成后给出的制度信息，用于右侧标题。 */
const opened = ref<Document | null>(null)
const searched = ref(false)
const uploading = ref(false)
const deleting = ref(false)
const resetting = ref(false)
const fileInput = ref<HTMLInputElement>()
const fileUrl = computed(() => `/api/documents/${props.id}/file#page=${props.page || 1}`)

async function search() {
  await guard(async () => { await library.load(); searched.value = library.search.trim() !== '' })
}
watch(() => [props.id, library.documents] as const, ([id, documents]) => {
  if (!id && documents.length) emit('select', documents[0]!.id, documents[0]!.match_page)
}, { immediate: true })
watch(() => props.id, () => { opened.value = null })

/** 批量上传的一份文件；status：queued 排队、parsing 解析中、done 已入库、failed 失败（message 为原因）。 */
interface BatchItem { filename: string; status: 'queued' | 'parsing' | 'done' | 'failed'; message: string; document: Document | null }
interface Batch { id: string; created_at: string; items: BatchItem[]; total: number; queued: number; parsing: number; done: number; failed: number; finished: boolean }
const STATUS = { queued: '排队中', parsing: '解析中', done: '已入库', failed: '失败' }
const STATUS_TYPE = { queued: 'info', parsing: 'warning', done: 'success', failed: 'danger' } as const
/** 最近一次批量上传；服务端只在内存中保留，重启后为空。 */
const batch = ref<Batch | null>(null)
const batchOpen = ref(false)
let pollTimer: ReturnType<typeof setTimeout> | undefined

async function upload(event: Event) {
  const input = event.target as HTMLInputElement
  const files = [...(input.files || [])]; if (!files.length) return
  uploading.value = true
  try {
    const data = new FormData()
    for (const file of files) data.append('files', file)
    batch.value = await api<Batch>('/document-batches', { method: 'POST', body: data })
    batchOpen.value = true
    follow()
  } catch (error) { showError(error) }
  finally { uploading.value = false; input.value = '' }
}
/** 轮询批次进度：有新文件入库时刷新列表，全部结束后提示成功和失败的份数。 */
function follow() {
  clearTimeout(pollTimer)
  const current = batch.value
  if (!current || current.finished) return
  pollTimer = setTimeout(async () => {
    try {
      const next = await api<Batch>(`/document-batches/${current.id}`)
      if (batch.value?.id !== current.id) return
      batch.value = next
      if (next.done !== current.done) await library.load()
      if (next.finished) {
        const text = `共 ${next.total} 份：成功 ${next.done} 份，失败 ${next.failed} 份`
        ElNotification({ title: '批量解析完成', message: text, type: next.failed ? 'warning' : 'success', duration: 0 })
      }
    } catch (error) { showError(error); return }
    follow()
  }, 2000)
}
function openDocument(item: BatchItem) {
  if (!item.document) return
  library.search = ''; searched.value = false
  void guard(() => library.load())
  emit('select', item.document.id)
}
async function loadLatestBatch() {
  if (!auth.isAdmin) return
  batch.value = (await api<Batch[]>('/document-batches'))[0] || null
  follow()
}
onUnmounted(() => clearTimeout(pollTimer))
async function remove() {
  const doc = opened.value
  if (!doc) return
  const signal = sessionSignal()
  try {
    await ElMessageBox.confirm(`确定删除“${doc.title}”吗？原文和检索索引将一并删除，历史对话保留，但其中的原文链接将失效。`, '删除制度', {
      confirmButtonText: '删除', cancelButtonText: '取消', type: 'warning',
    })
  } catch { return }
  // 确认框不随登录过期关闭；会话已结束时，浏览器里的登录可能已换成别的账号，不能再发删除。
  if (signal.aborted) return
  deleting.value = true
  try {
    await api(`/documents/${doc.id}`, { method: 'DELETE' })
    await library.load()
    emit('select')
    ElMessage.success('制度及检索索引已删除')
  } catch (error) { showError(error) }
  finally { deleting.value = false }
}
async function resetDemo() {
  const signal = sessionSignal()
  try {
    await ElMessageBox.confirm('将清空全部制度（包括真实制度）及所有用户的聊天记录，并恢复三份初始模拟制度。正在生成的回答会停止。此操作无法撤销，本地源文件和登录账号保留。', '重置测试数据', {
      confirmButtonText: '清空并重置', cancelButtonText: '取消', type: 'warning',
    })
  } catch { return }
  // 同上：会话已结束时不能再以别的账号发起重置。
  if (signal.aborted) return
  resetting.value = true
  try {
    await api('/admin/reset-demo', { method: 'POST' })
    chat.current = null; chat.conversations = []; chat.draft = ''; chat.answers = {}
    library.search = ''; searched.value = false
    await loadWorkspace()
    emit('select')
    ElMessage.success('已清空制度和聊天记录，并恢复三份模拟制度')
  } catch (error) { showError(error) }
  finally { resetting.value = false }
}
onMounted(() => guard(async () => { await library.load(); await loadLatestBatch() }))
</script>

<template>
  <div class="split">
    <aside class="list-pane">
      <div class="list-head">
        <slot name="tabs" />
        <div class="row">
          <el-input v-model="library.search" placeholder="输入问题或关键词搜索制度" maxlength="300" :prefix-icon="Search" clearable @keyup.enter="search" @clear="search" />
          <el-button @click="search">搜索</el-button>
        </div>
        <div v-if="auth.isAdmin" class="row">
          <el-button type="primary" :icon="Upload" :loading="uploading" :disabled="resetting" @click="fileInput?.click()">
            {{ uploading ? '正在上传…' : '上传 PDF' }}
          </el-button>
          <el-button text type="danger" :loading="resetting" :disabled="uploading || deleting" @click="resetDemo">重置测试数据</el-button>
          <input ref="fileInput" type="file" accept=".pdf,application/pdf" multiple hidden @change="upload" />
        </div>
        <button v-if="auth.isAdmin && batch" class="batch-bar" :class="{ busy: !batch.finished, bad: batch.finished && batch.failed }" @click="batchOpen = true">
          <template v-if="!batch.finished">后台解析中 {{ batch.done + batch.failed }}/{{ batch.total }}</template>
          <template v-else>上次批量上传：成功 {{ batch.done }} 份<template v-if="batch.failed">，失败 {{ batch.failed }} 份</template></template>
          <span class="batch-link">查看明细</span>
        </button>
      </div>
      <div class="list">
        <button
          v-for="doc in library.documents" :key="doc.id" class="list-item" :class="{ on: doc.id === id }"
          @click="emit('select', doc.id, doc.match_page)"
        >
          <div class="item-title"><el-icon class="file"><DocumentIcon /></el-icon><span>{{ doc.title }}</span></div>
          <div class="item-meta">
            PDF · {{ doc.page_count }} 页<template v-if="searched && doc.match_page"> · 第 {{ doc.match_page }} 页命中</template> · {{ day(doc.created_at) }}
          </div>
          <div class="item-text">{{ doc.preview }}</div>
        </button>
        <el-empty v-if="!library.documents.length" :image-size="80" :description="searched ? '没有找到匹配的制度，试试其他关键词' : '还没有制度'" />
      </div>
      <div class="list-foot">
        {{ auth.isAdmin ? '可一次选择多份 PDF，后台逐份解析。支持文字及扫描 PDF，单份不超过 20 MB、200 页；扫描页在本机识别，耗时较长。暂不支持加密文件。' : '制度由管理员维护，所有登录成员均可查询。' }}
      </div>
    </aside>

    <section class="pane">
      <template v-if="id">
        <header class="pane-head">
          <span class="kind-tag document">制度</span>
          <div class="pane-title">
            <h2>{{ opened?.title || '制度原文' }}</h2>
            <p v-if="opened">{{ opened.filename }} · {{ opened.page_count }} 页 · {{ opened.chunk_count }} 个检索片段 · {{ day(opened.created_at) }} 上传</p>
          </div>
          <a class="el-button el-button--small" :href="fileUrl" target="_blank" rel="noopener noreferrer"><el-icon><TopRight /></el-icon><span>新窗口打开</span></a>
          <el-button v-if="auth.isAdmin" size="small" type="danger" plain :loading="deleting" :disabled="!opened || resetting" @click="remove">删除制度</el-button>
        </header>
        <DocumentReader :key="id" :document-id="id" :page="page" @loaded="opened = $event" />
      </template>
      <div v-else class="pane-empty"><el-empty description="从左侧选择一份制度" /></div>
    </section>

    <el-dialog v-if="batch" v-model="batchOpen" title="批量上传结果" width="min(640px, 92vw)">
      <p class="batch-summary">
        共 {{ batch.total }} 份：成功 {{ batch.done }}，失败 {{ batch.failed }}<template v-if="!batch.finished">，待解析 {{ batch.queued + batch.parsing }}（可关闭此窗口，解析在后台继续）</template>
      </p>
      <el-table :data="batch.items" max-height="420" size="small">
        <el-table-column label="文件" min-width="200">
          <template #default="{ row }">
            <el-link v-if="row.document" class="batch-file" type="primary" @click="openDocument(row); batchOpen = false">{{ row.filename }}</el-link>
            <span v-else>{{ row.filename }}</span>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="90">
          <template #default="{ row }"><el-tag :type="STATUS_TYPE[row.status as BatchItem['status']]" size="small">{{ STATUS[row.status as BatchItem['status']] }}</el-tag></template>
        </el-table-column>
        <el-table-column label="说明" min-width="200">
          <template #default="{ row }">{{ row.status === 'done' ? `${row.document.page_count} 页 · ${row.document.chunk_count} 个检索片段` : row.message }}</template>
        </el-table-column>
      </el-table>
    </el-dialog>
  </div>
</template>

<style scoped>
.file { color: var(--doc); font-size: 18px; }
.batch-bar { display: flex; justify-content: space-between; gap: 8px; width: 100%; padding: 6px 10px; border: 1px solid var(--border); border-radius: 6px; background: transparent; color: var(--text-2); font-size: var(--fs-xs); cursor: pointer; text-align: left; }
.batch-bar.busy { color: var(--el-color-warning); }
.batch-bar.bad { color: var(--el-color-danger); }
.batch-link { color: var(--el-color-primary); white-space: nowrap; }
.batch-file { font-size: inherit; }
.batch-summary { margin: 0 0 10px; color: var(--text-2); }
</style>
