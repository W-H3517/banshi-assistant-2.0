<script setup lang="ts">
/** 知识库的制度页签：左侧目录树（搜索时为结果列表），右侧阅读器（切分预览 / 原文）。 */
import { computed, defineAsyncComponent, onMounted, ref, watch } from 'vue'
import { Document as DocumentIcon, Folder as FolderIcon, FolderAdd, Search, TopRight, Upload } from '@element-plus/icons-vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { api, sessionSignal, type Document, type Folder } from '../api'
import { day } from '../experience'
import { docTip, suggestTitle } from '../documentTitle'
import { guard, showError } from '../feedback'
import { useAuthStore } from '../stores/auth'
import { useLibraryStore } from '../stores/library'
import type FolderUploadComponent from './FolderUpload.vue'

// PDF 阅读器（含 PDF.js）打开制度时才下载；上传组件只有管理员用，也按需下载。
const DocumentReader = defineAsyncComponent(() => import('./DocumentReader.vue'))
const FolderUpload = defineAsyncComponent(() => import('./FolderUpload.vue'))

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
const deleting = ref(false)
const uploader = ref<InstanceType<typeof FolderUploadComponent>>()
const fileUrl = computed(() => `/api/documents/${props.id}/file#page=${props.page || 1}`)
const ROOT = 'root'
/** 当前选中的目录：上传放入这里，目录操作作用于它；null 为根目录。 */
const folderId = ref<string | null>(null)
const folderLabel = computed(() => folderId.value ? library.paths.get(folderId.value)! : '根目录')

interface Node { key: string; label: string; folder?: Folder; doc?: Document; children?: Node[] }
/** 目录树：根节点下先列目录再列制度，各自按名称排序。 */
const tree = computed<Node[]>(() => {
  const byName = (a: { label: string }, b: { label: string }) => a.label.localeCompare(b.label, 'zh-CN')
  const children = (parent: string | null): Node[] => [
    ...library.folders.filter(folder => folder.parent_id === parent)
      .map(folder => ({ key: folder.id, label: folder.name, folder, children: children(folder.id) })).sort(byName),
    ...library.documents.filter(doc => doc.folder_id === parent)
      .map(doc => ({ key: doc.id, label: doc.title, doc })).sort(byName),
  ]
  return [{ key: ROOT, label: '全部制度', children: children(null) }]
})
/** 打开的制度所在的各级目录，默认展开。 */
const expanded = computed(() => {
  const keys = [ROOT]
  let parent = library.documents.find(doc => doc.id === props.id)?.folder_id ?? null
  while (parent) { keys.push(parent); parent = library.folders.find(f => f.id === parent)!.parent_id }
  return keys
})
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

function clickNode(node: Node) {
  if (node.doc) emit('select', node.doc.id)
  else folderId.value = node.folder?.id ?? null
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
/** 只能删除空目录：有制度或下级目录时说明数量，不提供删除；正在上传到这里的文件由服务端拦截。 */
async function deleteFolder() {
  const folder = currentFolder()
  const path = library.paths.get(folder.id)
  const docs = library.all.filter(doc => doc.folder_id === folder.id).length
  const dirs = library.folders.filter(item => item.parent_id === folder.id).length
  if (docs || dirs) {
    const parts = [docs && `${docs} 份制度`, dirs && `${dirs} 个下级目录`].filter(Boolean).join('、')
    await ElMessageBox.alert(`“${path}”下还有 ${parts}，不能删除。请先把它们移到其他目录或删除，再删除这个目录。`, '目录不为空', {
      confirmButtonText: '知道了', type: 'warning',
    }).catch(() => {})
    return
  }
  try {
    await ElMessageBox.confirm(`“${path}”是空目录，确定删除吗？`, '删除目录', {
      confirmButtonText: '删除', cancelButtonText: '取消', type: 'warning',
    })
  } catch { return }
  await guard(async () => {
    await api(`/folders/${folder.id}`, { method: 'DELETE' })
    folderId.value = folder.parent_id
    await library.load()
  })
}

/** 移动制度或目录：选目标目录后提交。 */
const moving = ref<{ kind: 'document' | 'folder'; id: string; name: string } | null>(null)
const moveTarget = ref(ROOT)
function startMove(kind: 'document' | 'folder') {
  if (kind === 'document') {
    const doc = opened.value!
    moving.value = { kind, id: doc.id, name: doc.title }
    moveTarget.value = library.documents.find(item => item.id === doc.id)?.folder_id ?? ROOT
  } else {
    const folder = currentFolder()
    moving.value = { kind, id: folder.id, name: folder.name }
    moveTarget.value = folder.parent_id ?? ROOT
  }
}
async function move() {
  const target = moveTarget.value === ROOT ? null : moveTarget.value
  const item = moving.value!
  await guard(async () => {
    if (item.kind === 'document') {
      await api(`/documents/${item.id}`, { method: 'PATCH', body: JSON.stringify({ folder_id: target }) })
      if (opened.value?.id === item.id) opened.value = { ...opened.value, folder_id: target }
    } else {
      await api(`/folders/${item.id}`, { method: 'PATCH', body: JSON.stringify({ name: item.name, parent_id: target }) })
    }
    moving.value = null
    await library.load()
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
              <el-button link type="danger" @click="deleteFolder">删除</el-button>
            </template>
          </div>
          <FolderUpload ref="uploader" :folder-id="folderId" :folder-label="folderLabel" @changed="guard(() => library.load())" @open="openDocument" />
        </template>
      </div>
      <div class="list">
        <template v-if="searched">
          <button
            v-for="doc in library.documents" :key="doc.id" class="list-item" :class="{ on: doc.id === id }"
            @click="emit('select', doc.id, doc.match_page)"
          >
            <div class="item-title" :title="docTip(doc)"><el-icon class="file"><DocumentIcon /></el-icon><span>{{ doc.title }}</span></div>
            <div class="item-meta">
              {{ doc.folder_id ? library.paths.get(doc.folder_id) : '根目录' }} · {{ doc.page_count }} 页<template v-if="doc.match_page"> · 第 {{ doc.match_page }} 页命中</template>
            </div>
            <div class="item-text">{{ doc.preview }}</div>
          </button>
          <el-empty v-if="!library.documents.length" :image-size="80" description="没有找到匹配的制度，试试其他关键词" />
        </template>
        <el-tree
          v-else :data="tree" node-key="key" :current-node-key="id || folderId || ROOT" :default-expanded-keys="expanded"
          :expand-on-click-node="false" highlight-current class="doc-tree" @node-click="clickNode"
        >
          <template #default="{ data }">
            <span class="tree-node" :class="{ target: !data.doc && (data.folder?.id ?? null) === folderId }">
              <el-icon :class="data.doc ? 'file' : 'dir'"><DocumentIcon v-if="data.doc" /><FolderIcon v-else /></el-icon>
              <span class="tree-label" :title="data.doc ? docTip(data.doc) : data.label">{{ data.label }}</span>
              <span v-if="data.doc" class="tree-meta">{{ data.doc.page_count }} 页</span>
            </span>
          </template>
        </el-tree>
      </div>
      <div class="list-foot">
        {{ auth.isStaff ? '选中目录后上传，文件夹按原有层级放入该目录。上传前先查页数，可勾选要上传的文件；支持文字及扫描 PDF，单份不超过 20 MB，扫描页在本机识别，耗时较长。' : '制度由管理员维护，所有登录成员均可查询。' }}
      </div>
    </aside>

    <section class="pane">
      <template v-if="id">
        <header class="pane-head">
          <span class="kind-tag document">制度</span>
          <div class="pane-title">
            <h2 :title="opened?.title">{{ opened?.title || '制度原文' }}</h2>
            <p v-if="opened">{{ opened.folder_id ? library.paths.get(opened.folder_id) + ' · ' : '' }}{{ opened.filename }} · {{ opened.page_count }} 页 · {{ opened.chunk_count }} 个检索片段 · {{ day(opened.created_at) }} 上传</p>
          </div>
          <a class="el-button el-button--small" :href="fileUrl" target="_blank" rel="noopener noreferrer"><el-icon><TopRight /></el-icon><span>新窗口打开</span></a>
          <el-button v-if="auth.isStaff" size="small" :disabled="!opened" @click="startRename">改显示名</el-button>
          <el-button v-if="auth.isStaff" size="small" :disabled="!opened" @click="startMove('document')">移动</el-button>
          <el-button v-if="auth.isStaff" size="small" type="danger" plain :loading="deleting" :disabled="!opened" @click="remove">删除制度</el-button>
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
    <el-dialog :model-value="!!moving" :title="`移动“${moving?.name}”`" width="min(420px, 92vw)" @update:model-value="moving = null">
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
.dir { color: var(--el-color-warning); font-size: 18px; }
.folder-row { flex-wrap: wrap; row-gap: 2px; font-size: var(--fs-xs); color: var(--text-2); }
.folder-row .el-button { font-size: var(--fs-xs); }
.folder-row .el-button + .el-button { margin-left: -2px; }
/* 路径单独占一行，太长就换行；按钮在下一行，不会被挤掉。 */
.folder-now { flex: 1 1 100%; min-width: 0; line-height: 1.6; word-break: break-all; }
.doc-tree { background: transparent; }
.doc-tree :deep(.el-tree-node__content) { height: 32px; }
.tree-node { display: flex; align-items: center; gap: 6px; flex: 1; min-width: 0; padding-right: 8px; }
.tree-node.target .tree-label { font-weight: 600; }
.tree-label { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.tree-meta { margin-left: auto; flex-shrink: 0; font-size: var(--fs-xs); color: var(--text-3); }
.rename-note { margin: 8px 0 0; font-size: var(--fs-s); color: var(--text-2); line-height: 1.6; word-break: break-all; }
</style>
