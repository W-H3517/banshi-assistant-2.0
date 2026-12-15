<script setup lang="ts">
/**
 * 删除确认框：单份制度、目录和批量勾选都用它。打开时让后端按两种处理方式各试删一次，
 * 框里的数字就是确认后实际会删的；勾选的目录里有内容时才问保留还是一起删除。
 */
import { computed, ref, watch } from 'vue'
import { Document as DocumentIcon, Folder as FolderIcon } from '@element-plus/icons-vue'
import { api, sessionSignal } from '../api'
import { showError } from '../feedback'
import type { Selection } from '../librarySelection'
import { useLibraryStore } from '../stores/library'

/** 后端试删或删除后给出的摘要。 */
export interface DeletionSummary {
  documents: number; folders: number; contents: number; subfolders: number
  targets: string[]; blocked: string; marked: number; templated: number; reviewed: number
}
type Contents = 'keep' | 'delete'

const props = defineProps<{ target: Selection | null }>()
const emit = defineEmits<{ close: []; deleted: [summary: DeletionSummary] }>()
const library = useLibraryStore()
const plans = ref<Record<Contents, DeletionSummary> | null>(null)
const contents = ref<Contents>('keep')
const deleting = ref(false)
const plan = computed(() => plans.value?.[contents.value])
const askContents = computed(() => !!plans.value && plans.value.keep.contents + plans.value.keep.subfolders > 0)

function request(target: Selection, mode: Contents, dry_run: boolean) {
  return api<DeletionSummary>('/library/deletions', { method: 'POST', body: JSON.stringify({ ...target, contents: mode, dry_run }) })
}
watch(() => props.target, async target => {
  plans.value = null
  contents.value = 'keep'
  if (!target) return
  try {
    const [keep, remove] = await Promise.all([request(target, 'keep', true), request(target, 'delete', true)])
    if (props.target === target) plans.value = { keep, delete: remove }
  } catch (error) { showError(error); emit('close') }
})

/** 所选各项：目录写明里面有几份，制度写页数；太多时只列前几项。 */
const SHOWN = 6
const items = computed(() => {
  const target = props.target
  if (!target) return []
  const location = (folder: string | null) => folder ? library.paths.get(folder)! + '/' : ''
  const count = (folder: string): number => library.all.filter(doc => doc.folder_id === folder).length
    + library.folders.filter(f => f.parent_id === folder).reduce((sum, f) => sum + count(f.id), 0)
  return [
    ...target.folder_ids.map(id => ({ key: id, folder: true, label: library.paths.get(id)!, meta: `目录 · ${count(id)} 份` })),
    ...target.document_ids.map(id => library.all.find(doc => doc.id === id)!)
      .map(doc => ({ key: doc.id, folder: false, label: location(doc.folder_id) + doc.title, meta: `${doc.page_count} 页` })),
  ]
})
const title = computed(() => {
  const p = plan.value
  if (!p) return '删除'
  return '删除 ' + [p.documents && `${p.documents} 份制度`, p.folders && `${p.folders} 个目录`].filter(Boolean).join('和 ')
})
const question = computed(() => {
  const keep = plans.value!.keep
  const what = [keep.contents && `${keep.contents} 份制度`, keep.subfolders && `${keep.subfolders} 个下级目录`].filter(Boolean).join('和 ')
  const where = props.target!.folder_ids.length === 1 ? `“${library.folders.find(f => f.id === props.target!.folder_ids[0])!.name}”目录` : '所选目录'
  return `${where}里的 ${what}怎么处理？`
})
const keepLabel = computed(() => {
  const targets = plans.value!.keep.targets
  return targets.length === 1 ? `保留，移到上一级“${targets[0]}”` : '保留，各自移到上一级'
})
/** 影响说明：会删什么、其中哪些带人工整理过的标记，历史对话怎样。 */
const impact = computed(() => {
  const p = plan.value!
  if (!p.documents) return '只删除目录，不删除任何制度。'
  const extra = [p.marked && `${p.marked} 份的片段标记`, p.templated && `${p.templated} 份的填表模板`].filter(Boolean).join('、')
  const reviewed = p.reviewed ? `其中 ${p.reviewed} 份已人工校验。` : ''
  return `将删除 ${p.documents} 份制度的原文、检索索引${extra ? `，以及其中 ${extra}` : ''}。${reviewed}历史对话保留，里面的原文链接会失效。删除后不能恢复。`
})

async function confirm() {
  const target = props.target!
  const signal = sessionSignal()
  deleting.value = true
  try {
    // 会话已结束时，浏览器里的登录可能已换成别的账号，不能再发删除。
    if (signal.aborted) return
    const summary = await request(target, contents.value, false)
    emit('deleted', summary)
  } catch (error) { showError(error) }
  finally { deleting.value = false }
}
</script>

<template>
  <el-dialog :model-value="!!target" :title="title" width="min(500px, 92vw)" @update:model-value="emit('close')">
    <div v-loading="!plan" class="delete-body">
      <ul class="picked">
        <li v-for="item in items.slice(0, SHOWN)" :key="item.key">
          <el-icon :class="item.folder ? 'dir' : 'file'"><FolderIcon v-if="item.folder" /><DocumentIcon v-else /></el-icon>
          <span class="label" :title="item.label">{{ item.label }}</span>
          <span class="meta">{{ item.meta }}</span>
        </li>
        <li v-if="items.length > SHOWN" class="more">等 {{ items.length }} 项</li>
      </ul>
      <template v-if="plan">
        <template v-if="askContents">
          <p class="question">{{ question }}</p>
          <el-radio-group v-model="contents" class="choices">
            <el-radio value="keep" border>
              <span class="choice">{{ keepLabel }}<small>只删目录本身；同名目录会合并</small></span>
            </el-radio>
            <el-radio value="delete" border class="danger">
              <span class="choice">一起删除<small>目录和里面的 {{ plans!.delete.documents - plans!.keep.documents }} 份制度都删除</small></span>
            </el-radio>
          </el-radio-group>
        </template>
        <el-alert v-if="plan.blocked" :title="plan.blocked" type="warning" :closable="false" show-icon />
        <p v-else class="impact">{{ impact }}</p>
      </template>
    </div>
    <template #footer>
      <el-button @click="emit('close')">取消</el-button>
      <el-button type="danger" :loading="deleting" :disabled="!plan || !!plan.blocked" @click="confirm">{{ title }}</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.delete-body { min-height: 80px; }
.picked { margin: 0; padding: 0; list-style: none; border: 1px solid var(--border); border-radius: var(--radius); }
.picked li { display: flex; align-items: center; gap: 8px; padding: 6px 12px; border-bottom: 1px solid var(--border); font-size: var(--fs-s); }
.picked li:last-child { border-bottom: 0; }
.picked .label { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.picked .meta, .picked .more { flex-shrink: 0; font-size: var(--fs-xs); color: var(--text-3); }
.file { color: var(--doc); }
.dir { color: var(--el-color-warning); }
.question { margin: 14px 0 0; font-size: var(--fs-s); color: var(--text-2); }
.choices { display: grid; gap: 8px; margin-top: 8px; }
.choices .el-radio { height: auto; margin: 0; padding: 10px 12px; align-items: flex-start; }
.choices .el-radio.danger.is-checked { --el-color-primary: var(--danger); border-color: var(--danger); background: #fdf1f1; }
.choice { display: flex; flex-direction: column; gap: 2px; white-space: normal; line-height: 1.5; }
.choice small { font-size: var(--fs-xs); color: var(--text-3); }
.impact { margin: 12px 0 0; padding: 8px 12px; border-radius: var(--radius-s); background: var(--surface-2); font-size: var(--fs-xs); line-height: 1.8; color: var(--text-2); }
.el-alert { margin-top: 12px; }
</style>
