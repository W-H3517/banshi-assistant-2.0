<script setup lang="ts">
/** 知识库的制度页签：左侧目录树（搜索时为结果列表），右侧阅读器（切分预览 / 原文）。 */
import { computed, defineAsyncComponent, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { Document as DocumentIcon, FolderAdd, Search, Select, TopRight, Upload } from '@element-plus/icons-vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { api, DOCUMENT_KINDS, type Document, type DocumentKind, type Folder } from '../api'
import { day } from '../experience'
import { docTip, suggestTitle } from '../documentTitle'
import { guard, showError } from '../feedback'
import { useLibrarySelection, type Selection } from '../librarySelection'
import type { ReviewFilter } from '../libraryTree'
import { useAuthStore } from '../stores/auth'
import { useLibraryStore } from '../stores/library'
import type { DeletionSummary } from './DeleteDialog.vue'
import type { Batch } from './FolderUpload.vue'
import type FolderUploadComponent from './FolderUpload.vue'
import LibraryTree from './LibraryTree.vue'

// PDF 阅读器（含 PDF.js）打开制度时才下载；上传组件只有管理员用，也按需下载。
const DocumentReader = defineAsyncComponent(() => import('./DocumentReader.vue'))
const FolderUpload = defineAsyncComponent(() => import('./FolderUpload.vue'))
const SelectionBar = defineAsyncComponent(() => import('./SelectionBar.vue'))
const ReviewToggle = defineAsyncComponent(() => import('./ReviewToggle.vue'))
const DeleteDialog = defineAsyncComponent(() => import('./DeleteDialog.vue'))

const props = defineProps<{
  /** 当前打开的制度；为空时自动打开列表里的第一份。 */
  id?: string
  page?: number
}>()
const emit = defineEmits<{ select: [id?: string, page?: number] }>()
const auth = useAuthStore()
const library = useLibraryStore()
/** 阅读器加载完成后给出的制度信息，用于右侧标题。 */
const opened = ref<Document | null>(null)
const searched = ref(false)
const uploader = ref<InstanceType<typeof FolderUploadComponent>>()
const fileUrl = computed(() => `/api/documents/${props.id}/file#page=${props.page || 1}`)
const ROOT = 'root'
/** 当前选中的目录：上传放入这里，目录操作作用于它；null 为根目录。 */
const folderId = ref<string | null>(null)
const folderLabel = computed(() => folderId.value ? library.paths.get(folderId.value)! : '根目录')

const folderOptions = computed(() => {
  const children = (parent: string | null): { value: string; label: string; children: unknown[] }[] =>
    library.folders.filter(folder => folder.parent_id === parent)
      .map(folder => ({ value: folder.id, label: folder.name, children: children(folder.id) }))
      .sort((a, b) => a.label.localeCompare(b.label, 'zh-CN'))
  return [{ value: ROOT, label: '根目录', children: children(null) }]
})

async function search() {
  await guard(async () => { await library.load(); searched.value = library.search.trim() !== '' })
}
watch(() => [props.id, library.documents] as const, ([id, documents]) => {
  if (!id && documents.length) emit('select', documents[0]!.id, documents[0]!.match_page)
}, { immediate: true })
watch(() => props.id, () => { opened.value = null })
watch(() => library.folders, folders => {
  if (folderId.value && !folders.some(folder => folder.id === folderId.value)) folderId.value = null
})

/** 选择模式：目录树和搜索结果都可勾选，底部操作栏发起批量移动、删除；完成或按 Esc 退出。 */
const selecting = ref(false)
const selection = useLibrarySelection(() => ({ folders: library.folders, documents: library.all }))
function select(on: boolean) {
  selecting.value = on
  selection.clear()
}
function escape(event: KeyboardEvent) {
  if (event.key === 'Escape' && selecting.value && !deleteTarget.value && !moving.value) select(false)
}
onMounted(() => window.addEventListener('keydown', escape))
onBeforeUnmount(() => window.removeEventListener('keydown', escape))
watch(() => [library.all, library.folders], () => selection.prune())
const resultsPicked = computed(() => library.documents.every(doc => selection.docs.value.has(doc.id)))
function pickResults() {
  const on = !resultsPicked.value
  for (const doc of library.documents) selection.set('document', doc.id, on)
}
function openDocument(id: string) {
  library.search = ''; searched.value = false
  void guard(() => library.load())
  emit('select', id)
}

async function askName(title: string, value = '') {
  try {
    const { value: name } = await ElMessageBox.prompt('目录名称', title, {
      inputValue: value, confirmButtonText: '确定', cancelButtonText: '取消',
      inputValidator: text => !!text.trim() && !/[/\\]/.test(text) || '名称不能为空，也不能包含 / 或 \\',
    })
    return name.trim()
  } catch { return null }
}
async function createFolder() {
  const name = await askName(`在“${folderLabel.value}”下新建目录`)
  if (!name) return
  await guard(async () => {
    const folder = await api<Folder>('/folders', { method: 'POST', body: JSON.stringify({ name, parent_id: folderId.value }) })
    await library.load()
    folderId.value = folder.id
  })
}
function currentFolder() { return library.folders.find(folder => folder.id === folderId.value)! }
async function renameFolder() {
  const folder = currentFolder()
  const name = await askName('目录改名', folder.name)
  if (!name || name === folder.name) return
  await guard(async () => {
    await api(`/folders/${folder.id}`, { method: 'PATCH', body: JSON.stringify({ name, parent_id: folder.parent_id }) })
    await library.load()
  })
}
/** 人工校验：进度、按状态筛选目录树，以及批量标记。 */
const FILTERS: { value: ReviewFilter; label: string }[] = [
  { value: 'all', label: '全部' }, { value: 'none', label: '未校验' }, { value: 'stale', label: '待复核' },
  { value: 'outdated', label: '旧版索引' }]
const filter = ref<ReviewFilter>('all')
const reviewCounts = computed(() => {
  const count = (state: string) => library.all.filter(doc => doc.review?.state === state).length
  return { done: count('done'), none: count('none'), stale: count('stale'), outdated: library.all.filter(doc => doc.outdated).length }
})
/** “旧版索引”只在有旧版索引（或正筛选它）时显示。 */
const filters = computed(() => FILTERS.filter(item => item.value !== 'outdated' || reviewCounts.value.outdated || filter.value === 'outdated'))
watch(() => reviewCounts.value.outdated, count => { if (!count && filter.value === 'outdated') filter.value = 'all' })
async function review(reviewed: boolean) {
  const ids = [...selection.docs.value]
  if (!ids.length) { ElMessage.info('所选目录里没有制度'); return }
  await guard(async () => {
    await api('/library/review', { method: 'PUT', body: JSON.stringify({ document_ids: ids, reviewed }) })
    await library.load()
    selection.clear()
    ElMessage.success(`已将 ${ids.length} 份${reviewed ? '标为已校验' : '取消校验'}`)
  })
}

/** 重建所选制度的索引：排进解析队列，进度和上传一起显示；完成后切分有变化的已校验制度变成待复核。 */
async function reindex() {
  const ids = [...selection.docs.value]
  if (!ids.length) { ElMessage.info('所选目录里没有制度'); return }
  try {
    await ElMessageBox.confirm(
      `用库里保存的原 PDF，按当前切分规则重新解析这 ${ids.length} 份制度。扫描页要重新识别，耗时较长；解析在后台排队进行，期间照常可以提问。` +
      '片段标记会自动重新挂上；已校验的制度切分有变化时会变成“待复核”，切分没变的保持已校验。',
      '重建索引', { confirmButtonText: `重建 ${ids.length} 份`, cancelButtonText: '取消' })
  } catch { return }
  await guard(async () => {
    const batch = await api<Batch>('/library/reindex', { method: 'POST', body: JSON.stringify({ document_ids: ids }) })
    uploader.value?.track(batch)
    selection.clear()
  })
}

/** 删除确认框的对象：单份制度、当前目录或批量勾选。 */
const deleteTarget = ref<Selection | null>(null)
/** 删除后：打开的制度被删了就打开原来排在它后面、仍在库里的一份。 */
async function deleted(summary: DeletionSummary) {
  const order = library.all.map(doc => doc.id)
  deleteTarget.value = null
  await guard(() => library.load())
  selection.clear()
  if (props.id && !library.availableIds.includes(props.id)) {
    const after = order.slice(order.indexOf(props.id) + 1).find(id => library.availableIds.includes(id))
    emit('select', after)
  }
  ElMessage.success(summary.documents ? `已删除 ${summary.documents} 份制度` : `已删除 ${summary.folders} 个目录`)
}

/** 移动制度或目录（单份、当前目录或批量勾选）：选目标目录后提交。 */
const moving = ref<{ target: Selection; name: string } | null>(null)
const moveTarget = ref(ROOT)
function startMove(kind: 'document' | 'folder' | 'selection') {
  if (kind === 'document') {
    const doc = opened.value!
    moving.value = { target: { document_ids: [doc.id], folder_ids: [] }, name: `“${doc.title}”` }
    moveTarget.value = library.all.find(item => item.id === doc.id)?.folder_id ?? ROOT
  } else if (kind === 'folder') {
    const folder = currentFolder()
    moving.value = { target: { document_ids: [], folder_ids: [folder.id] }, name: `“${folder.name}”` }
    moveTarget.value = folder.parent_id ?? ROOT
  } else {
    moving.value = { target: selection.value.value, name: '所选的制度和目录' }
    moveTarget.value = folderId.value ?? ROOT
  }
}
async function move() {
  const target = moveTarget.value === ROOT ? null : moveTarget.value
  const { target: picked } = moving.value!
  await guard(async () => {
    await api('/library/moves', { method: 'POST', body: JSON.stringify({ ...picked, folder_id: target }) })
    if (opened.value && picked.document_ids.includes(opened.value.id)) opened.value = { ...opened.value, folder_id: target }
    moving.value = null
    await library.load()
    selection.clear()
    ElMessage.success(`已移到“${target ? library.paths.get(target) : '根目录'}”`)
  })
}

/** 正在改显示名的制度；显示名只影响展示和检索返回，原始文件名不变。 */
const renaming = ref<Document | null>(null)
const newTitle = ref('')
const savingTitle = ref(false)
const suggested = computed(() => renaming.value ? suggestTitle(renaming.value.filename) : '')
function startRename() {
  if (!opened.value) return
  renaming.value = opened.value
  newTitle.value = opened.value.title
}
async function saveTitle() {
  const doc = renaming.value
  if (!doc) return
  savingTitle.value = true
  try {
    const { title } = await api<{ title: string }>(`/documents/${doc.id}/title`, { method: 'PUT', body: JSON.stringify({ title: newTitle.value }) })
    if (opened.value?.id === doc.id) opened.value = { ...opened.value, title }
    renaming.value = null
    await library.load()
    ElMessage.success('显示名已保存，检索结果和引用即时使用新名称')
  } catch (error) { showError(error) }
  finally { savingTitle.value = false }
}

/** 高级管理员改文件类型：类型变了后台按新类型重建这一份，进度和上传一起显示。 */
const kindEditing = ref<Document | null>(null)
const newKind = ref<DocumentKind>('regulation')
const savingKind = ref(false)
function startKind() {
  if (!opened.value) return
  kindEditing.value = opened.value
  newKind.value = opened.value.kind
}
async function saveKind() {
  const doc = kindEditing.value
  if (!doc) return
  savingKind.value = true
  try {
    const { kind, batch } = await api<{ kind: DocumentKind; batch: Batch | null }>(
      `/documents/${doc.id}/kind`, { method: 'PUT', body: JSON.stringify({ kind: newKind.value }) })
    if (opened.value?.id === doc.id) opened.value = { ...opened.value, kind }
    kindEditing.value = null
    if (batch) uploader.value?.track(batch)
    await library.load()
    ElMessage.success(batch ? '类型已修改，正在按新类型重建这一份的索引' : '类型没有变化')
  } catch (error) { showError(error) }
  finally { savingKind.value = false }
}

/** 术语词典：加进检索分词的单位专有叫法，每行一个；保存即生效，不用重建索引。只有高级管理员能改。 */
const glossaryOpen = ref(false)
const glossaryDraft = ref('')
const savingGlossary = ref(false)
async function editGlossary() {
  await guard(async () => {
    glossaryDraft.value = (await api<{ words: string[] }>('/glossary')).words.join('\n')
    glossaryOpen.value = true
  })
}
async function saveGlossary() {
  savingGlossary.value = true
  try {
    const words = glossaryDraft.value.split('\n').map(word => word.trim()).filter(Boolean)
    const saved = await api<{ words: string[] }>('/glossary', { method: 'PUT', body: JSON.stringify({ words }) })
    glossaryOpen.value = false
    ElMessage.success(`术语词典已保存（${saved.words.length} 个词），检索即时生效`)
  } catch (error) { showError(error) }
  finally { savingGlossary.value = false }
}

onMounted(() => guard(() => library.load()))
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
        <template v-if="auth.isStaff">
          <div class="row">
            <el-button type="primary" :icon="Upload" @click="uploader?.pickFolder()">上传文件夹</el-button>
            <el-button @click="uploader?.pickFiles()">上传文件</el-button>
          </div>
          <div class="row folder-row">
            <span class="folder-now" :title="folderLabel">放入：{{ folderLabel }}</span>
            <el-button link type="primary" :icon="FolderAdd" @click="createFolder">新建</el-button>
            <template v-if="folderId">
              <el-button link type="primary" @click="renameFolder">改名</el-button>
              <el-button link type="primary" @click="startMove('folder')">移动</el-button>
              <el-button link type="danger" @click="deleteTarget = { document_ids: [], folder_ids: [folderId] }">删除</el-button>
            </template>
          </div>
          <div v-if="!searched" class="review-progress" :title="`已人工校验 ${reviewCounts.done} 份，共 ${library.all.length} 份`">
            <span>人工校验</span>
            <el-progress :percentage="library.all.length ? reviewCounts.done / library.all.length * 100 : 0" :show-text="false" :stroke-width="6" status="success" />
            <span class="count"><b>{{ reviewCounts.done }}</b>/{{ library.all.length }}</span>
          </div>
          <div class="row select-row">
            <div v-if="!searched" class="segmented filters" role="tablist" aria-label="按人工校验筛选">
              <button v-for="item in filters" :key="item.value" role="tab" :aria-selected="filter === item.value" :class="{ on: filter === item.value }" @click="filter = item.value">
                {{ item.value === 'all' ? item.label : `${item.label} ${reviewCounts[item.value]}` }}
              </button>
            </div>
            <el-button v-if="auth.isSuper && !selecting" link type="primary" @click="editGlossary">术语词典</el-button>
            <el-button v-if="!selecting" link type="primary" :icon="Select" @click="select(true)">选择</el-button>
            <el-button v-else link type="primary" class="done" @click="select(false)">完成</el-button>
          </div>
          <FolderUpload ref="uploader" :folder-id="folderId" :folder-label="folderLabel" @changed="guard(() => library.load())" @open="openDocument" />
        </template>
      </div>
      <div class="list">
        <template v-if="searched">
          <el-button v-if="selecting && library.documents.length" link type="primary" class="pick-all" @click="pickResults">
            {{ resultsPicked ? '取消全选' : `全选 ${library.documents.length} 条结果` }}
          </el-button>
          <button
            v-for="doc in library.documents" :key="doc.id" class="list-item" :class="{ on: !selecting && doc.id === id }"
            @click="selecting ? selection.set('document', doc.id, !selection.docs.value.has(doc.id)) : emit('select', doc.id, doc.match_page)"
          >
            <div class="item-title" :title="docTip(doc)">
              <el-checkbox v-if="selecting" :model-value="selection.docs.value.has(doc.id)" class="pick" @click.prevent />
              <el-icon class="file"><DocumentIcon /></el-icon><span>{{ doc.title }}</span>
            </div>
            <div class="item-meta">
              {{ doc.folder_id ? library.paths.get(doc.folder_id) : '根目录' }} · {{ doc.page_count }} 页<template v-if="doc.match_page"> · 第 {{ doc.match_page }} 页命中</template>
            </div>
            <div class="item-text">{{ doc.preview }}</div>
          </button>
          <el-empty v-if="!library.documents.length" :image-size="80" description="没有找到匹配的制度，试试其他关键词" />
        </template>
        <LibraryTree
          v-else :id="id" :folder-id="folderId" :selection="selecting ? selection : undefined" :filter="auth.isStaff ? filter : undefined"
          @open="docId => emit('select', docId)" @focus="key => folderId = key"
        />
      </div>
      <SelectionBar v-if="selecting" :selection="selection" @review="review" @reindex="reindex" @move="startMove('selection')" @remove="deleteTarget = selection.value.value" />
      <div v-else class="list-foot">
        {{ auth.isStaff ? '选中目录后上传，文件夹按原有层级放入该目录。上传前先查页数，可勾选要上传的文件；支持文字及扫描 PDF，单份不超过 20 MB，扫描页在本机识别，耗时较长。' : '制度由管理员维护，所有登录成员均可查询。' }}
      </div>
    </aside>

    <section class="pane">
      <template v-if="id">
        <header class="pane-head">
          <span class="kind-tag document">制度</span>
          <div class="pane-title">
            <h2 :title="opened?.title">{{ opened?.title || '制度原文' }}</h2>
            <p v-if="opened">{{ opened.folder_id ? library.paths.get(opened.folder_id) + ' · ' : '' }}{{ opened.filename }} · {{ DOCUMENT_KINDS[opened.kind] }} · {{ opened.page_count }} 页 · {{ opened.chunk_count }} 个检索片段 · {{ day(opened.created_at) }} 上传</p>
          </div>
          <a class="el-button el-button--small" :href="fileUrl" target="_blank" rel="noopener noreferrer"><el-icon><TopRight /></el-icon><span>新窗口打开</span></a>
          <el-button v-if="auth.isStaff" size="small" :disabled="!opened" @click="startRename">改显示名</el-button>
          <el-button v-if="auth.isSuper" size="small" :disabled="!opened" @click="startKind">文件类型</el-button>
          <el-button v-if="auth.isStaff" size="small" :disabled="!opened" @click="startMove('document')">移动</el-button>
          <el-button v-if="auth.isStaff" size="small" type="danger" plain :disabled="!opened" @click="deleteTarget = { document_ids: [id], folder_ids: [] }">删除</el-button>
          <ReviewToggle v-if="auth.isStaff" :id="id" @open="docId => emit('select', docId)" />
        </header>
        <DocumentReader :key="id" :document-id="id" :page="page" @loaded="opened = $event" />
      </template>
      <div v-else class="pane-empty"><el-empty description="从左侧选择一份制度" /></div>
    </section>

    <el-dialog :model-value="!!renaming" title="改显示名" width="min(480px, 92vw)" @update:model-value="renaming = null">
      <el-input v-model="newTitle" maxlength="200" show-word-limit placeholder="留空则恢复为原始文件名" @keyup.enter="saveTitle" />
      <p class="rename-note">原始文件名：{{ renaming?.filename }}（不会改变，上传查重按文件内容）</p>
      <p v-if="suggested && suggested !== newTitle" class="rename-note">
        建议：<el-button link type="primary" @click="newTitle = suggested">{{ suggested }}</el-button>
      </p>
      <p class="rename-note">显示名用于资料库、检索结果和回答引用，改后即时生效，不需要重建索引。</p>
      <template #footer>
        <el-button @click="renaming = null">取消</el-button>
        <el-button type="primary" :loading="savingTitle" @click="saveTitle">保存</el-button>
      </template>
    </el-dialog>
    <DeleteDialog v-if="auth.isStaff" :target="deleteTarget" @close="deleteTarget = null" @deleted="deleted" />
    <el-dialog v-model="glossaryOpen" title="术语词典" width="min(520px, 92vw)">
      <p class="rename-note">每行一个本单位的专有叫法，如“公务卡”“公务之家”“三公经费”。检索时会把它们当成一个整词，避免被切碎（例如“公务卡”被切成“公务”，和公务出差、公务接待混在一起）。</p>
      <el-input v-model="glossaryDraft" type="textarea" :rows="12" placeholder="公务卡&#10;公务之家&#10;三公经费" />
      <p class="rename-note">保存后检索立即生效，不需要重建索引。每个词至少两个字，不含空格和标点。</p>
      <template #footer>
        <el-button @click="glossaryOpen = false">取消</el-button>
        <el-button type="primary" :loading="savingGlossary" @click="saveGlossary">保存</el-button>
      </template>
    </el-dialog>

    <el-dialog :model-value="!!kindEditing" title="文件类型" width="min(480px, 92vw)" @update:model-value="kindEditing = null">
      <el-radio-group v-model="newKind">
        <el-radio v-for="(label, value) in DOCUMENT_KINDS" :key="value" :value="value">{{ label }}</el-radio>
      </el-radio-group>
      <p class="rename-note">不同类型按各自的规则切分：正式制度按公文格式；手册指南另把“（二）……？”这类编号问句和下面的答案合成一段。</p>
      <p class="rename-note">上传时按原始文件名自动判断（含“手册”“指南”“常见问题”“问答”的算手册指南）。改了类型会在后台重建这一份的索引。</p>
      <template #footer>
        <el-button @click="kindEditing = null">取消</el-button>
        <el-button type="primary" :loading="savingKind" @click="saveKind">保存</el-button>
      </template>
    </el-dialog>

    <el-dialog :model-value="!!moving" :title="`移动${moving?.name}`" width="min(420px, 92vw)" @update:model-value="moving = null">
      <el-tree-select v-model="moveTarget" :data="folderOptions" check-strictly default-expand-all :render-after-expand="false" style="width: 100%" />
      <template #footer>
        <el-button @click="moving = null">取消</el-button>
        <el-button type="primary" @click="move">移动</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.file { color: var(--doc); font-size: 18px; }
.folder-row { flex-wrap: wrap; row-gap: 2px; font-size: var(--fs-xs); color: var(--text-2); }
.folder-row .el-button { font-size: var(--fs-xs); }
.folder-row .el-button + .el-button { margin-left: -2px; }
/* 路径单独占一行，太长就换行；按钮在下一行，不会被挤掉。 */
.folder-now { flex: 1 1 100%; min-width: 0; line-height: 1.6; word-break: break-all; }
.select-row { justify-content: space-between; margin-top: -4px; }
/* 标题栏按钮多，窄时换行，标题至少留出能读的宽度。 */
.pane-head { flex-wrap: wrap; }
.pane-title { min-width: 220px; }
.select-row > .el-button { margin-left: auto; }
.filters button { padding: 3px 10px; font-size: var(--fs-xs); }
.review-progress { display: flex; align-items: center; gap: 10px; font-size: var(--fs-xs); color: var(--text-2); }
.review-progress .el-progress { flex: 1; }
.review-progress .count { white-space: nowrap; }
.review-progress b { color: var(--text); }
.select-row .done { font-weight: 600; }
.pick { height: auto; }
.pick-all { margin: 2px 0 6px 12px; }
.rename-note { margin: 8px 0 0; font-size: var(--fs-s); color: var(--text-2); line-height: 1.6; word-break: break-all; }
</style>
