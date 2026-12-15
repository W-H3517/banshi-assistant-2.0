<script setup lang="ts">
/** 制度目录树：平时点制度打开、点目录选为当前目录；选择模式下每行可勾选，按住 Shift 连选。 */
import { computed, ref, watch } from 'vue'
import { Document as DocumentIcon, Folder as FolderIcon } from '@element-plus/icons-vue'
import type { Document, Folder } from '../api'
import { docTip } from '../documentTitle'
import type { LibrarySelection } from '../librarySelection'
import { useLibraryStore } from '../stores/library'

const props = defineProps<{
  /** 当前打开的制度。 */
  id?: string
  /** 当前目录，null 为根目录。 */
  folderId: string | null
  selection?: LibrarySelection
}>()
const emit = defineEmits<{ open: [id: string]; focus: [folderId: string | null] }>()
const library = useLibraryStore()
const ROOT = 'root'

interface Node { key: string; label: string; folder?: Folder; doc?: Document; children?: Node[] }
/** 根节点下先列目录再列制度，各自按名称排序。 */
const tree = computed<Node[]>(() => {
  const byName = (a: { label: string }, b: { label: string }) => a.label.localeCompare(b.label, 'zh-CN')
  const children = (parent: string | null): Node[] => [
    ...library.folders.filter(folder => folder.parent_id === parent)
      .map(folder => ({ key: folder.id, label: folder.name, folder, children: children(folder.id) })).sort(byName),
    ...library.all.filter(doc => doc.folder_id === parent)
      .map(doc => ({ key: doc.id, label: doc.title, doc })).sort(byName),
  ]
  return [{ key: ROOT, label: '全部制度', children: children(null) }]
})

/** 展开的目录：默认展开打开的制度所在的各级目录，之后随用户展开、收起变化，Shift 连选按它算可见行。 */
const expanded = ref(new Set([ROOT]))
watch(() => [props.id, library.all] as const, () => {
  let parent = library.all.find(doc => doc.id === props.id)?.folder_id ?? null
  while (parent) { expanded.value.add(parent); parent = library.folders.find(f => f.id === parent)?.parent_id ?? null }
}, { immediate: true })
const defaultExpanded = computed(() => [...expanded.value])
/** 当前可见的行，从上到下。 */
const visible = computed(() => {
  const rows: Node[] = []
  const walk = (nodes: Node[]) => {
    for (const node of nodes) {
      rows.push(node)
      if (node.children && expanded.value.has(node.key)) walk(node.children)
    }
  }
  walk(tree.value)
  return rows.filter(node => node.key !== ROOT)
})

function checked(node: Node) {
  const s = props.selection!
  return node.doc ? s.docs.value.has(node.key) : s.folders.value.has(node.key)
}
function indeterminate(node: Node) {
  return !node.doc && props.selection!.partial.value.has(node.key)
}
function rootState() {
  const top = tree.value[0]!.children!
  const on = top.length > 0 && top.every(checked)
  return { on, half: !on && top.some(node => checked(node) || indeterminate(node)) }
}
function toggleRoot() {
  const on = !rootState().on
  for (const node of tree.value[0]!.children!) props.selection!.set(node.doc ? 'document' : 'folder', node.key, on)
}

let anchor: string | null = null
/** 勾选一行；按住 Shift 时把上次点的行到这一行之间的可见行都设成同样状态。 */
function toggle(node: Node, event: MouseEvent) {
  if (node.key === ROOT) { toggleRoot(); return }
  const on = !checked(node)
  const rows = visible.value
  const from = rows.findIndex(row => row.key === anchor)
  const to = rows.findIndex(row => row.key === node.key)
  const range = event.shiftKey && from >= 0 ? rows.slice(Math.min(from, to), Math.max(from, to) + 1) : [node]
  for (const row of range) props.selection!.set(row.doc ? 'document' : 'folder', row.key, on)
  anchor = node.key
}

function click(node: Node, _: unknown, __: unknown, event: MouseEvent) {
  if (props.selection) toggle(node, event)
  else if (node.doc) emit('open', node.doc.id)
  else emit('focus', node.folder?.id ?? null)
}
</script>

<template>
  <el-tree
    :data="tree" node-key="key" :current-node-key="selection ? undefined : id || folderId || ROOT"
    :default-expanded-keys="defaultExpanded" :expand-on-click-node="false" :highlight-current="!selection"
    class="doc-tree" :class="{ selecting: selection }"
    @node-click="click" @node-expand="(node: Node) => expanded.add(node.key)" @node-collapse="(node: Node) => expanded.delete(node.key)"
  >
    <template #default="{ data }">
      <span class="tree-node" :class="{ target: !selection && !data.doc && (data.folder?.id ?? null) === folderId }">
        <el-checkbox
          v-if="selection" class="pick"
          :model-value="data.key === ROOT ? rootState().on : checked(data)"
          :indeterminate="data.key === ROOT ? rootState().half : indeterminate(data)"
          @click.stop.prevent="toggle(data, $event)"
        />
        <el-icon :class="data.doc ? 'file' : 'dir'"><DocumentIcon v-if="data.doc" /><FolderIcon v-else /></el-icon>
        <span class="tree-label" :title="data.doc ? docTip(data.doc) : data.label">{{ data.label }}</span>
        <span v-if="data.doc" class="tree-meta">{{ data.doc.page_count }} 页</span>
      </span>
    </template>
  </el-tree>
</template>

<style scoped>
.file { color: var(--doc); font-size: 18px; }
.dir { color: var(--el-color-warning); font-size: 18px; }
.doc-tree { background: transparent; }
.doc-tree :deep(.el-tree-node__content) { height: 32px; }
.tree-node { display: flex; align-items: center; gap: 6px; flex: 1; min-width: 0; padding-right: 8px; }
.tree-node.target .tree-label { font-weight: 600; }
.tree-label { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.tree-meta { margin-left: auto; flex-shrink: 0; font-size: var(--fs-xs); color: var(--text-3); }
.pick { height: auto; margin-right: 2px; }
</style>
