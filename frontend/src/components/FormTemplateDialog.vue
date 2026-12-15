<script setup lang="ts">
/**
 * 标记或修改填表模板：页码范围、表名、附件号、栏目（一行一个）。
 * “识别栏目”让模型看这几页的图片给出草稿，管理员改好再保存；保存后这几页的片段不参与检索。
 */
import { reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { api, isAbortError, type FormTemplate } from '../api'

const props = defineProps<{ documentId: string; pageCount: number; page: number; template?: FormTemplate | null }>()
const visible = defineModel<boolean>({ required: true })
const emit = defineEmits<{ changed: [] }>()

const form = reactive({ first_page: 1, last_page: 1, name: '', attachment: '', fields: '' })
const saving = ref(false)
const recognizing = ref(false)

watch(visible, open => {
  if (!open) return
  const t = props.template
  Object.assign(form, t
    ? { first_page: t.first_page, last_page: t.last_page, name: t.name, attachment: t.attachment, fields: t.fields.join('\n') }
    : { first_page: props.page, last_page: props.page, name: '', attachment: '', fields: '' })
})

function fail(cause: unknown, fallback: string) {
  if (!isAbortError(cause)) ElMessage.error(cause instanceof Error ? cause.message : fallback)
}
async function recognize() {
  recognizing.value = true
  try {
    const draft = await api<{ name: string; attachment: string; fields: string[] }>(
      `/documents/${props.documentId}/form-templates/recognize`,
      { method: 'POST', body: JSON.stringify({ first_page: form.first_page, last_page: form.last_page }) },
    )
    Object.assign(form, { name: draft.name, attachment: draft.attachment, fields: draft.fields.join('\n') })
    ElMessage.success('已填入识别结果，请核对后保存')
  } catch (cause) { fail(cause, '识别失败') } finally { recognizing.value = false }
}
async function save() {
  saving.value = true
  const body = JSON.stringify({ ...form, fields: form.fields.split('\n').map(f => f.trim()).filter(Boolean) })
  try {
    await (props.template
      ? api(`/form-templates/${props.template.id}`, { method: 'PUT', body })
      : api(`/documents/${props.documentId}/form-templates`, { method: 'POST', body }))
    visible.value = false
    emit('changed')
  } catch (cause) { fail(cause, '保存失败') } finally { saving.value = false }
}
async function remove() {
  if (!props.template) return
  saving.value = true
  try {
    await api(`/form-templates/${props.template.id}`, { method: 'DELETE' })
    visible.value = false
    emit('changed')
  } catch (cause) { fail(cause, '撤销失败') } finally { saving.value = false }
}
</script>

<template>
  <el-dialog v-model="visible" :title="template ? '修改填表模板' : '标为填表模板'" width="520px" append-to-body>
    <p class="hint">模板页的片段不参与检索，改由下面的表名、附件号和栏目作检索入口；模型命中后会看这几页的原页图片。</p>
    <el-form label-width="72px" @submit.prevent>
      <el-form-item label="页码">
        <el-input-number v-model="form.first_page" :min="1" :max="pageCount" :precision="0" size="small" aria-label="开始页" />
        <span class="to">至</span>
        <el-input-number v-model="form.last_page" :min="form.first_page" :max="pageCount" :precision="0" size="small" aria-label="结束页" />
        <el-button size="small" class="recognize" :loading="recognizing" @click="recognize">识别栏目</el-button>
      </el-form-item>
      <el-form-item label="表名" required><el-input v-model="form.name" maxlength="100" placeholder="如：发票申请表" /></el-form-item>
      <el-form-item label="附件号"><el-input v-model="form.attachment" maxlength="50" placeholder="如：附件2（可选）" /></el-form-item>
      <el-form-item label="栏目">
        <el-input v-model="form.fields" type="textarea" :autosize="{ minRows: 4, maxRows: 12 }" placeholder="一行一个，如：&#10;申请部门&#10;发票抬头&#10;金额" />
      </el-form-item>
    </el-form>
    <template #footer>
      <el-button v-if="template" type="danger" plain :loading="saving" @click="remove">撤销模板</el-button>
      <el-button @click="visible = false">取消</el-button>
      <el-button type="primary" :loading="saving" :disabled="!form.name.trim()" @click="save">保存</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.hint { margin: 0 0 14px; color: var(--text-3); font-size: var(--fs-xs); line-height: 1.6; }
.to { margin: 0 8px; color: var(--text-2); }
.recognize { margin-left: 12px; }
.el-input-number { width: 90px; }
</style>
