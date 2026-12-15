<script setup lang="ts">
/**
 * 阅读区标题栏的人工校验：未校验时是“标为已校验”，已校验时显示校验人和日期（点一下取消），
 * 旁边给出“下一份未校验”，看一份标一份，一路往下。
 */
import { computed, h, ref } from 'vue'
import { Check, Right } from '@element-plus/icons-vue'
import { ElMessage } from 'element-plus'
import { api, type Document } from '../api'
import { showError } from '../feedback'
import { buildTree, documentOrder } from '../libraryTree'
import { useLibraryStore } from '../stores/library'

const props = defineProps<{ id: string }>()
const emit = defineEmits<{ open: [id: string] }>()
const library = useLibraryStore()
const saving = ref(false)
const date = (value: string) => new Date(value).toLocaleDateString('zh-CN', { month: 'numeric', day: 'numeric' })
const doc = computed(() => library.all.find(item => item.id === props.id))
const state = computed(() => doc.value?.review?.state)
/** 目录树顺序里这一份之后（到底后从头）第一份不是“已校验”的。 */
const next = computed<Document | undefined>(() => {
  const order = documentOrder(buildTree(library.folders, library.all))
  const at = order.findIndex(item => item.id === props.id)
  return [...order.slice(at + 1), ...order.slice(0, at)].find(item => item.review?.state !== 'done')
})

async function save(reviewed: boolean, undo = true) {
  saving.value = true
  try {
    await api('/library/review', { method: 'PUT', body: JSON.stringify({ document_ids: [props.id], reviewed }) })
    await library.loadDocuments()
    if (undo) {
      const message = ElMessage({
        type: 'success',
        message: h('span', [reviewed ? '已标为已校验 ' : '已取消校验 ',
          h('a', { class: 'undo', onClick: () => { message.close(); void save(!reviewed, false) } }, '撤销')]),
      })
    }
  } catch (error) { showError(error) }
  finally { saving.value = false }
}
</script>

<template>
  <template v-if="doc?.review">
    <el-button
      v-if="state === 'done'" size="small" class="reviewed" :loading="saving"
      :title="`${doc.review.by} ${date(doc.review.at!)} 校验；点击取消校验`" @click="save(false)"
    >
      <el-icon><Check /></el-icon><span>已校验</span><small>{{ doc.review.by }} · {{ date(doc.review.at!) }}</small>
    </el-button>
    <el-button
      v-else size="small" :type="state === 'stale' ? 'warning' : 'primary'" plain :loading="saving" :icon="Check"
      :title="state === 'stale' ? '校验后重建过索引，切分可能变了，请重新看一遍' : '看过切分预览、确认解析和切分无误'"
      @click="save(true)"
    >
      {{ state === 'stale' ? '重新确认校验' : '标为已校验' }}
    </el-button>
    <el-button v-if="state === 'done' && next" size="small" type="primary" :title="`打开下一份未校验：${next.title}`" @click="emit('open', next.id)">
      下一份<el-icon class="el-icon--right"><Right /></el-icon>
    </el-button>
  </template>
</template>

<style scoped>
.reviewed { --el-button-bg-color: #eef9f4; --el-button-border-color: #bfe5d4; --el-button-text-color: var(--success); --el-button-hover-bg-color: #e2f4ec; --el-button-hover-border-color: var(--success); --el-button-hover-text-color: var(--success); }
.reviewed .el-icon { margin-right: 4px; }
.reviewed small { margin-left: 6px; font-size: var(--fs-xs); color: var(--text-3); }
</style>
<style>
.el-message .undo { margin-left: 6px; color: var(--primary); cursor: pointer; }
</style>
