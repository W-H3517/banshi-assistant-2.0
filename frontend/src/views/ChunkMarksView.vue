<script setup lang="ts">
/**
 * 片段标记：列出被标为有问题、不参与检索的片段，以及重建索引后找不到对应片段的失效标记。
 * 右侧打开该制度的切分预览并选中片段，在预览里直接改标记；失效标记只能看快照、清除。
 * “填表模板”列出各制度里标为填表模板的页，右侧打开该页，点页上的模板标签修改或撤销。
 */
import { computed, defineAsyncComponent, onMounted, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { api, isAbortError, type FormTemplate } from '../api'
import { guard } from '../feedback'

const DocumentReader = defineAsyncComponent(() => import('../components/DocumentReader.vue'))

interface MarkItem {
  id: string; excluded: boolean; problem: boolean; note: string; lost: boolean; updated_at: string; updated_by: string
  document_id: string; document_title: string; ordinal: number | null; page: number; content: string
}
const filters = { problem: '有问题', excluded: '不参与检索', lost: '失效', all: '全部', forms: '填表模板' } as const
const status = ref<keyof typeof filters>('problem')
const items = ref<MarkItem[]>([])
const loading = ref(false)
const currentId = ref<string>()
const current = computed(() => items.value.find(item => item.id === currentId.value))
const templates = ref<FormTemplate[]>([])
const currentTemplate = computed(() => templates.value.find(item => item.id === currentId.value))
const empty = computed(() => status.value === 'forms' ? !templates.value.length : !items.value.length)

async function load() {
  loading.value = true
  try {
    if (status.value === 'forms') {
      templates.value = await api<FormTemplate[]>('/form-templates')
      if (!currentTemplate.value) currentId.value = templates.value[0]?.id
      return
    }
    items.value = await api<MarkItem[]>(`/chunk-marks?status=${status.value}`)
    if (!current.value) currentId.value = items.value[0]?.id
  } finally { loading.value = false }
}
async function clearLost(item: MarkItem) {
  try {
    await api(`/chunk-marks/${item.id}`, { method: 'PUT', body: JSON.stringify({ excluded: false, problem: false, note: item.note }) })
    currentId.value = undefined
    await load()
  } catch (cause) {
    if (!isAbortError(cause)) ElMessage.error(cause instanceof Error ? cause.message : '清除失败')
  }
}
const day = (value: string) => new Date(value).toLocaleString('zh-CN')

watch(status, () => { currentId.value = undefined; void guard(load) })
onMounted(() => guard(load))
</script>

<template>
  <section class="marks-page">
    <div class="toolbar">
      <div class="segmented" role="tablist" aria-label="标记类型">
        <button v-for="(label, key) in filters" :key="key" role="tab" :aria-selected="status === key" :class="{ on: status === key }" @click="status = key">{{ label }}</button>
      </div>
      <small>不参与检索的片段搜不到；模型看原页时仍能看到这段原文。</small>
    </div>
    <div class="split">
      <aside class="list-pane" v-loading="loading">
        <div class="list">
          <template v-if="status !== 'forms'">
            <button v-for="item in items" :key="item.id" class="list-item" :class="{ on: item.id === currentId }" @click="currentId = item.id">
              <span class="item-labels">
                <span v-if="item.lost" class="kind-tag warn">失效</span>
                <span v-if="item.excluded" class="kind-tag gone">不参与检索</span>
                <span v-if="item.problem" class="kind-tag bad">有问题</span>
              </span>
              <span class="item-title"><span>{{ item.document_title }}</span></span>
              <span class="item-meta">第 {{ item.page }} 页<template v-if="item.ordinal !== null"> · 片段 {{ item.ordinal + 1 }}</template> · {{ item.updated_by }} · {{ day(item.updated_at) }}</span>
              <span v-if="item.note" class="item-note">{{ item.note }}</span>
              <span class="item-text">{{ item.content }}</span>
            </button>
          </template>
          <template v-if="status === 'forms'">
            <button v-for="item in templates" :key="item.id" class="list-item" :class="{ on: item.id === currentId }" @click="currentId = item.id">
              <span class="item-title"><span>{{ item.name }}</span></span>
              <span class="item-meta">{{ item.document_title }} · 第 {{ item.first_page }}<template v-if="item.last_page > item.first_page">～{{ item.last_page }}</template> 页<template v-if="item.attachment"> · {{ item.attachment }}</template> · {{ item.updated_by }} · {{ day(item.updated_at) }}</span>
              <span class="item-text">{{ item.fields.join('、') }}</span>
            </button>
          </template>
          <el-empty v-if="!loading && empty" :image-size="72" :description="status === 'forms' ? '还没有标记填表模板' : '没有这类标记'" />
        </div>
      </aside>
      <section class="pane">
        <DocumentReader
          v-if="status === 'forms' && currentTemplate" :key="currentTemplate.document_id"
          :document-id="currentTemplate.document_id" :page="currentTemplate.first_page" @marked="load"
        />
        <template v-else-if="status !== 'forms' && current">
          <div v-if="current.lost" class="lost">
            <p>重建索引后找不到这段文字对应的片段（解析结果有变化），标记已失效。下面是标记时的片段文字。</p>
            <pre>{{ current.content }}</pre>
            <p v-if="current.note">说明：{{ current.note }}</p>
            <el-button size="small" @click="clearLost(current)">清除标记</el-button>
          </div>
          <DocumentReader v-else :key="current.document_id" :document-id="current.document_id" :page="current.page" :ordinal="current.ordinal ?? undefined" @marked="load" />
        </template>
        <div v-else class="pane-empty"><el-empty :image-size="72" description="选择左侧的标记查看" /></div>
      </section>
    </div>
  </section>
</template>

<style scoped>
.marks-page { flex: 1; min-height: 0; display: flex; flex-direction: column; }
.toolbar { display: flex; align-items: center; flex-wrap: wrap; gap: 12px; padding: 10px 16px; background: var(--surface); border-bottom: 1px solid var(--border); }
.toolbar small { color: var(--text-3); }
.item-labels { display: flex; gap: 6px; margin-bottom: 6px; }
.item-labels:empty { display: none; }
.kind-tag.gone { background: var(--sidebar); color: var(--text-2); }
.kind-tag.bad { background: var(--danger); color: #fff; }
.item-note { display: block; margin-bottom: 4px; color: var(--text); font-size: var(--fs-s); }
.lost { padding: 20px; line-height: 1.7; }
.lost pre { padding: 12px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--surface); font: inherit; white-space: pre-wrap; }
</style>
