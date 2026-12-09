<script setup lang="ts">
/**
 * 回答下方的赞踩：再点同一个即撤销，赞踩之间可直接切换。点踩立即记下，
 * 同时展开原因和说明卡片，选填；收起卡片也保留点踩。
 */
import { ref } from 'vue'
import { ElMessage } from 'element-plus'
import { EditPen } from '@element-plus/icons-vue'
import { api } from '../api'
import { reasons, reasonText, type Rating, type Reason } from '../answerFeedback'
import { guard } from '../feedback'

const props = defineProps<{ conversationId: string; index: number; value?: Rating }>()
const emit = defineEmits<{ change: [value: Rating | undefined] }>()
const open = ref(false)
const working = ref(false)
const picked = ref<Reason[]>([])
const comment = ref('')

const path = () => `/conversations/${props.conversationId}/feedback/${props.index}`

async function save(body: Partial<Rating>) {
  const value = await api<Rating>(path(), { method: 'PUT', body: JSON.stringify(body) })
  emit('change', value)
}
function run(action: () => Promise<unknown>) {
  if (working.value) return
  working.value = true
  void guard(action).finally(() => { working.value = false })
}
function edit() {
  picked.value = [...(props.value?.reasons || [])]
  comment.value = props.value?.comment || ''
  open.value = true
}
function rate(rating: Rating['rating']) {
  run(async () => {
    if (props.value?.rating === rating) {
      await api(path(), { method: 'DELETE' })
      emit('change', undefined)
      open.value = false
      return
    }
    await save({ rating })
    if (rating === 'up') { open.value = false; ElMessage.success('感谢反馈') }
    else edit()
  })
}
function toggle(reason: Reason) {
  picked.value = picked.value.includes(reason) ? picked.value.filter(r => r !== reason) : [...picked.value, reason]
}
function submit() {
  run(async () => {
    await save({ rating: 'down', reasons: picked.value, comment: comment.value })
    open.value = false
    ElMessage.success('感谢反馈，我们会据此改进')
  })
}
</script>

<template>
  <span class="rating">
    <button
      type="button" :class="{ on: value?.rating === 'up' }" :aria-pressed="value?.rating === 'up'"
      :title="value?.rating === 'up' ? '撤销点赞' : '有帮助'" :disabled="working" @click="rate('up')"
    >
      <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M7 10v11H3V10h4Zm2 11V10l4.5-7a2.5 2.5 0 0 1 2.4 3.1L15 10h5a2 2 0 0 1 2 2.3l-1.3 7A2 2 0 0 1 18.7 21H9Z" /></svg>
    </button>
    <button
      type="button" :class="{ on: value?.rating === 'down' }" :aria-pressed="value?.rating === 'down'"
      :title="value?.rating === 'down' ? '撤销点踩' : '有问题'" :disabled="working" @click="rate('down')"
    >
      <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M17 14V3h4v11h-4Zm-2-11v11l-4.5 7a2.5 2.5 0 0 1-2.4-3.1L9 14H4a2 2 0 0 1-2-2.3l1.3-7A2 2 0 0 1 5.3 3H15Z" /></svg>
    </button>
    <button v-if="value?.rating === 'down' && !open" type="button" class="edit" title="修改原因和说明" @click="edit">
      <el-icon><EditPen /></el-icon>
    </button>
  </span>
  <div v-if="open" class="rating-card">
    <p class="rating-title">哪里有问题？<small>可多选，也可不选</small></p>
    <div class="rating-reasons">
      <button v-for="reason in reasons" :key="reason" type="button" :class="{ on: picked.includes(reason) }" @click="toggle(reason)">
        {{ reasonText[reason] }}
      </button>
    </div>
    <el-input v-model="comment" type="textarea" :autosize="{ minRows: 2, maxRows: 6 }" maxlength="500" show-word-limit placeholder="选填：正确答案是什么、哪里不对" />
    <div class="rating-foot">
      <span>反馈会连同本次问答提供给管理员，用于改进回答。</span>
      <el-button size="small" :disabled="working" @click="open = false">收起</el-button>
      <el-button size="small" type="primary" :loading="working" @click="submit">提交</el-button>
    </div>
  </div>
</template>

<style scoped>
.rating { display: inline-flex; align-items: center; gap: 2px; margin-top: 10px; vertical-align: top; }
.rating button { display: inline-grid; place-items: center; width: 28px; height: 28px; padding: 0; border: 1px solid transparent; border-radius: var(--radius-s); background: none; color: var(--text-3); }
.rating button:hover:not(:disabled) { background: var(--surface-2); color: var(--primary); }
.rating button.on { color: var(--primary); }
.rating svg { width: 16px; height: 16px; fill: none; stroke: currentColor; stroke-width: 1.8; stroke-linejoin: round; }
.rating button.on svg { fill: var(--primary-soft); }
.rating .edit { font-size: var(--fs-s); }
.rating-card { margin-top: 8px; padding: 12px 14px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--surface-2); font-size: var(--fs-s); }
.rating-title { margin: 0 0 8px; font-weight: 600; color: var(--text); }
.rating-title small { margin-left: 6px; font-weight: 400; font-size: var(--fs-xs); color: var(--text-3); }
.rating-reasons { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 10px; }
.rating-reasons button { padding: 3px 10px; border: 1px solid var(--border-strong); border-radius: 14px; background: var(--surface); font-size: var(--fs-xs); color: var(--text-2); }
.rating-reasons button.on { border-color: var(--primary); background: var(--primary-soft); color: var(--primary); }
.rating-foot { display: flex; align-items: center; gap: 8px; margin-top: 10px; }
.rating-foot span { flex: 1; font-size: var(--fs-xs); color: var(--text-3); }
.rating-foot .el-button { margin: 0; }
</style>
