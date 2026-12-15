<script setup lang="ts">
/** 选择模式下浮在列表底部的操作栏：说明选了多少，发起批量操作。 */
import { computed } from 'vue'
import type { LibrarySelection } from '../librarySelection'

const props = defineProps<{ selection: LibrarySelection }>()
defineEmits<{ review: [reviewed: boolean]; reindex: []; move: []; remove: [] }>()
const summary = computed(() => {
  const docs = props.selection.docs.value.size
  const dirs = props.selection.value.value.folder_ids.length
  return [docs && `${docs} 份制度`, dirs && `${dirs} 个目录`].filter(Boolean).join(' · ')
})
</script>

<template>
  <div class="selection-bar">
    <div class="bar-title">
      <span>{{ selection.empty.value ? '勾选制度或目录' : `已选 ${summary}` }}</span>
      <span class="bar-hint">Shift 点选可连选</span>
    </div>
    <div class="bar-actions">
      <el-button size="small" :disabled="selection.empty.value" @click="$emit('review', true)">标为已校验</el-button>
      <el-button size="small" :disabled="selection.empty.value" @click="$emit('review', false)">取消校验</el-button>
      <el-button size="small" :disabled="selection.empty.value" title="用库里保存的原 PDF 按当前切分规则重新解析" @click="$emit('reindex')">重建索引</el-button>
      <el-button size="small" :disabled="selection.empty.value" @click="$emit('move')">移动到…</el-button>
      <el-button size="small" type="danger" :disabled="selection.empty.value" @click="$emit('remove')">删除</el-button>
    </div>
  </div>
</template>

<style scoped>
.selection-bar { margin: 8px; padding: 10px 12px; border-radius: var(--radius-l); background: var(--brand-dark); color: var(--on-primary); box-shadow: 0 6px 20px rgba(20, 40, 80, .25); }
.bar-title { display: flex; justify-content: space-between; gap: 8px; margin-bottom: 8px; font-size: var(--fs-s); }
.bar-hint { font-size: var(--fs-xs); color: var(--brand-muted); white-space: nowrap; }
.bar-actions { display: flex; flex-wrap: wrap; gap: 6px; }
.bar-actions .el-button { margin: 0; }
.bar-actions .el-button:not(.el-button--danger) { --el-button-bg-color: rgba(255, 255, 255, .1); --el-button-border-color: rgba(255, 255, 255, .2); --el-button-text-color: var(--on-primary); --el-button-hover-bg-color: rgba(255, 255, 255, .2); --el-button-hover-border-color: rgba(255, 255, 255, .3); --el-button-hover-text-color: var(--on-primary); --el-button-disabled-bg-color: rgba(255, 255, 255, .05); --el-button-disabled-border-color: rgba(255, 255, 255, .1); --el-button-disabled-text-color: var(--brand-caption); }
</style>
