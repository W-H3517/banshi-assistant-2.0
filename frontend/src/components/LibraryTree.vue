<script setup lang="ts">
/**
 * 制度目录树：平时点制度打开、点目录选为当前目录；选择模式下每行可勾选，按住 Shift 连选。
 * 管理员另看到人工校验状态：制度后 ✓ 已校验或“待复核”，目录后“已校验/共几份”；索引按旧版规则建立的标“旧版”；可按状态筛选。
 */
import { computed, ref, watch } from 'vue'
import { Check, Document as DocumentIcon, Folder as FolderIcon } from '@element-plus/icons-vue'
import { docTip } from '../documentTitle'
import type { LibrarySelection } from '../librarySelection'
import { buildTree, matches, ROOT, type ReviewFilter, type TreeNode as Node } from '../libraryTree'
import { useLibraryStore } from '../stores/library'

const props = defineProps<{
  /** 当前打开的制度。 */
  id?: string
  /** 当前目录，null 为根目录。 */
  folderId: string | null
  selection?: LibrarySelection
  /** 按人工校验状态筛选；不传时不显示校验状态（普通员工）。 */
  filter?: ReviewFilter
}>()
const emit = defineEmits<{ open: [id: string]; focus: [folderId: string | null] }>()
const library = useLibraryStore()
const reviewing = computed(() => !!props.filter)
const tree = computed(() => buildTree(library.folders, library.all,
  props.filter && props.filter !== 'all' ? doc => matches(doc, props.filter!) : undefined))
/** 目录 ID → [已校验份数, 共几份]，含各级下级目录。 */
const tally = computed(() => {
  const counts = new Map<string, [number, number]>()
  for (const doc of library.all) {
    let parent = doc.folder_id
    while (parent) {
      const [done, total] = counts.get(parent) ?? [0, 0]
      counts.set(parent, [done + (doc.review?.state === 'done' ? 1 : 0), total + 1])
      parent = library.folders.find(f => f.id === parent)?.parent_id ?? null
    }
  }
  return counts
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
/** 设置一行的勾选。筛选时目录只代表筛出来的那些制度，不连带勾上被筛掉的。 */
function apply(node: Node, on: boolean) {
  const filtered = props.filter && props.filter !== 'all'
  if (node.doc || !filtered) props.selection!.set(node.doc ? 'document' : 'folder', node.key, on)
  else for (const child of node.children ?? []) apply(child, on)
}
function toggleRoot() {
  const on = !rootState().on
  for (const node of tree.value[0]!.children!) apply(node, on)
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
  for (const row of range) apply(row, on)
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
        <span v-if="data.doc" class="tree-meta">
          <template v-if="reviewing">
            <el-icon v-if="data.doc.review?.state === 'done'" class="reviewed" title="已人工校验"><Check /></el-icon>
            <span v-else-if="data.doc.review?.state === 'stale'" class="stale" title="校验后重建过索引，切分可能变了">待复核</span>
            <span v-if="data.doc.outdated" class="outdated" title="索引按旧版切分规则建立，可以照常使用；选中后可重建">旧版</span>
          </template>
          {{ data.doc.page_count }} 页
        </span>
        <span v-else-if="reviewing && data.folder && tally.get(data.key)" class="tree-meta" title="已校验 / 共几份">
          {{ tally.get(data.key)![0] }}/{{ tally.get(data.key)![1] }}
        </span>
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
.tree-meta { display: flex; align-items: center; gap: 6px; margin-left: auto; flex-shrink: 0; font-size: var(--fs-xs); color: var(--text-3); }
.reviewed { color: var(--success); font-size: 14px; }
.outdated { margin-left: 4px; padding: 0 6px; border: 1px solid var(--border); border-radius: var(--radius-s); color: var(--text-2); font-size: 11px; line-height: 18px; }
.stale { padding: 0 6px; border-radius: var(--radius-s); background: var(--warn-soft); color: var(--warn); font-size: 11px; line-height: 18px; }
.pick { height: auto; margin-right: 2px; }
</style>
