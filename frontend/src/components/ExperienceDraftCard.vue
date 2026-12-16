<script setup lang="ts">
import { computed, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { api } from '../api'
import { showError } from '../feedback'
import { statusText, statusType, type OwnExperience } from '../experience'
import type { ExperienceDraft } from '../experienceDraft'
import TagInput from './TagInput.vue'

// 回答里模型起草的一条经验：员工可原地修改，提交审核或存为草稿；保存过的显示状态，不再重复提交。
const props = defineProps<{
  draft: ExperienceDraft; conversationId: string; messageIndex: number; ordinal: number
  saved?: OwnExperience; tagOptions: string[]
}>()
const emit = defineEmits<{ saved: [experience: OwnExperience] }>()
const text = ref(props.draft.text)
const tags = ref([...props.draft.tags])
const saving = ref<'draft' | 'submit' | null>(null)
const ready = computed(() => text.value.trim() !== '' && tags.value.some(tag => tag.trim()))

async function save(submit: boolean) {
  saving.value = submit ? 'submit' : 'draft'
  try {
    const source = { conversation_id: props.conversationId, message_index: props.messageIndex, ordinal: props.ordinal }
    const saved = await api<OwnExperience>('/experiences', {
      method: 'POST', body: JSON.stringify({ text: text.value, tags: tags.value, submit, source }),
    })
    ElMessage.success(submit ? '已提交，等待管理员审核' : '已存为草稿，可在“我的记录”里修改后提交')
    emit('saved', saved)
  } catch (error) { showError(error, '保存失败') }
  finally { saving.value = null }
}
</script>

<template>
  <section class="draft-card">
    <header>
      <strong>经验草稿</strong>
      <el-tag v-if="saved" :type="statusType[saved.status]" size="small">{{ statusText[saved.status] }}</el-tag>
      <span v-else>可直接提交，也可以先改再提交</span>
    </header>
    <template v-if="saved">
      <p class="saved-text">{{ saved.text }}</p>
      <div class="saved-tags"><span v-for="tag in saved.tags" :key="tag">{{ tag }}</span></div>
      <footer>
        <span>{{ saved.status === 'draft' ? '草稿仅自己可见，可在“我的记录”里修改后提交。' : '提交后由管理员审核，发布时署名显示为“某同事”。' }}</span>
        <router-link :to="{ name: 'mine' }">我的记录</router-link>
      </footer>
    </template>
    <template v-else>
      <el-input v-model="text" type="textarea" :autosize="{ minRows: 2, maxRows: 10 }" maxlength="5000" aria-label="经验内容" />
      <TagInput v-model="tags" :options="tagOptions" />
      <footer>
        <span>提交后由管理员审核，发布时署名显示为“某同事”。</span>
        <el-button size="small" :disabled="!ready || saving !== null" :loading="saving === 'draft'" @click="save(false)">存为草稿</el-button>
        <el-button size="small" type="primary" :disabled="!ready || saving !== null" :loading="saving === 'submit'" @click="save(true)">提交审核</el-button>
      </footer>
    </template>
  </section>
</template>

<style scoped>
.draft-card { display: grid; gap: 10px; margin: 4px 0 12px; padding: 12px 14px; border: 1px solid var(--exp-line); border-radius: var(--radius); background: var(--exp-soft); min-width: 0; }
.draft-card header { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.draft-card header strong { color: var(--exp); font-size: var(--fs-s); }
.draft-card header span { font-size: var(--fs-xs); color: var(--text-2); }
.saved-text { margin: 0; font-size: var(--fs); line-height: 1.8; white-space: pre-wrap; overflow-wrap: anywhere; }
.saved-tags { display: flex; gap: 6px; flex-wrap: wrap; }
.saved-tags span { padding: 2px 8px; border-radius: var(--radius-s); background: var(--surface); color: var(--exp); font-size: var(--fs-xs); }
.draft-card footer { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.draft-card footer span { margin-right: auto; font-size: var(--fs-xs); color: var(--text-2); }
.draft-card footer a { font-size: var(--fs-xs); color: var(--primary); }
.draft-card footer .el-button { margin-left: 0; }
</style>
