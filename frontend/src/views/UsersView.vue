<script setup lang="ts">
/**
 * 高级管理员管理账号：新建、批量导入、改姓名、授予或撤销管理员、停用启用、重置密码、强制下线，查看操作记录。
 * 高级管理员账号只能在后台用脚本设置，这里只能改其姓名、强制下线。
 */
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Plus, Upload } from '@element-plus/icons-vue'
import { api } from '../api'
import { guard, showError } from '../feedback'
import { useAuthStore } from '../stores/auth'

interface ManagedUser {
  id: string; username: string; name: string; role: 'admin' | 'manager' | 'employee'; disabled: boolean
  must_change_password: boolean; created_at: string | null; last_login_at: string | null; sessions: number
}
interface UserEvent { id: string; action: string; detail: string; created_at: string; actor: string; target: string }

const auth = useAuthStore()
const roleText = { admin: '高级管理员', manager: '管理员', employee: '普通员工' }
const actionText: Record<string, string> = {
  create: '新建账号', rename: '改姓名', role: '改角色', disable: '停用', enable: '启用',
  reset_password: '重置密码', logout: '强制下线',
}
const users = ref<ManagedUser[]>([])
const events = ref<UserEvent[]>([])
const loading = ref(true)
const keyword = ref('')
const showEvents = ref(false)
const shown = computed(() => {
  const q = keyword.value.trim().toLowerCase()
  return q ? users.value.filter(u => u.username.toLowerCase().includes(q) || u.name.toLowerCase().includes(q)) : users.value
})

function rowClass({ row }: { row: ManagedUser }) { return row.disabled ? 'off' : '' }
function time(value: string | null) {
  return value ? new Date(value).toLocaleString('zh-CN', { hour12: false }) : '—'
}
async function load() {
  loading.value = true
  try {
    users.value = await api<ManagedUser[]>('/admin/users')
    if (showEvents.value) events.value = await api<UserEvent[]>('/admin/user-events')
  } catch (error) { showError(error, '加载失败') }
  finally { loading.value = false }
}
async function toggleEvents() {
  showEvents.value = !showEvents.value
  if (showEvents.value) await guard(async () => { events.value = await api<UserEvent[]>('/admin/user-events') })
}

/** 新建与编辑共用一个对话框；编辑时不填账号和密码。 */
const editor = reactive({ open: false, id: '', username: '', name: '', role: 'employee' as ManagedUser['role'], password: '', saving: false })
const editingSuper = computed(() => editor.role === 'admin')
function openCreate() {
  Object.assign(editor, { open: true, id: '', username: '', name: '', role: 'employee', password: '' })
}
function openEdit(user: ManagedUser) {
  Object.assign(editor, { open: true, id: user.id, username: user.username, name: user.name, role: user.role, password: '' })
}
async function saveEditor() {
  editor.saving = true
  try {
    if (editor.id) {
      const change = editingSuper.value ? { name: editor.name } : { name: editor.name, role: editor.role }
      await api(`/admin/users/${editor.id}`, { method: 'PATCH', body: JSON.stringify(change) })
      ElMessage.success('已保存')
    } else {
      await api('/admin/users', { method: 'POST', body: JSON.stringify({
        username: editor.username, name: editor.name, role: editor.role, password: editor.password }) })
      ElMessage.success(`已新建 ${editor.username}，请把初始密码告诉本人，首次登录须修改`)
    }
    editor.open = false
    await load()
  } catch (error) { showError(error) }
  finally { editor.saving = false }
}

/** 批量导入：每行“账号,姓名”（逗号、制表符或空格分隔），共用一个初始密码。 */
const importer = reactive({ open: false, text: '', password: '', saving: false })
const importRows = computed(() => importer.text.split('\n').map(line => line.trim()).filter(Boolean).map(line => {
  const [username = '', ...rest] = line.split(/[,，\t ]+/)
  return { username, name: rest.join(' ') }
}))
async function saveImport() {
  if (importRows.value.some(row => !row.name)) { ElMessage.error('每行需要“账号,姓名”两项'); return }
  importer.saving = true
  try {
    const result = await api<{ created: number }>('/admin/users/import', {
      method: 'POST', body: JSON.stringify({ rows: importRows.value, password: importer.password }) })
    ElMessage.success(`已导入 ${result.created} 个账号，首次登录须修改初始密码`)
    Object.assign(importer, { open: false, text: '', password: '' })
    await load()
  } catch (error) { showError(error) }
  finally { importer.saving = false }
}

const resetter = reactive({ open: false, user: null as ManagedUser | null, password: '', saving: false })
function openReset(user: ManagedUser) { Object.assign(resetter, { open: true, user, password: '' }) }
async function saveReset() {
  resetter.saving = true
  try {
    await api(`/admin/users/${resetter.user!.id}/password`, { method: 'POST', body: JSON.stringify({ password: resetter.password }) })
    ElMessage.success('已重置，该账号已下线，下次登录须修改密码')
    resetter.open = false
    await load()
  } catch (error) { showError(error) }
  finally { resetter.saving = false }
}

async function confirmThen(message: string, title: string, action: () => Promise<unknown>) {
  try { await ElMessageBox.confirm(message, title, { confirmButtonText: '确定', cancelButtonText: '取消', type: 'warning' }) }
  catch { return }
  await guard(async () => { await action(); await load() })
}
function toggleDisabled(user: ManagedUser) {
  return user.disabled
    ? confirmThen(`启用后 ${user.name}（${user.username}）可以重新登录。`, '启用账号', () =>
      api(`/admin/users/${user.id}`, { method: 'PATCH', body: JSON.stringify({ disabled: false }) }))
    : confirmThen(`停用后 ${user.name}（${user.username}）立即下线且不能登录，聊天和经验等记录保留。`, '停用账号', () =>
      api(`/admin/users/${user.id}`, { method: 'PATCH', body: JSON.stringify({ disabled: true }) }))
}
function forceLogout(user: ManagedUser) {
  return confirmThen(`${user.name}（${user.username}）在所有电脑上的登录都会退出，需重新登录。`, '强制下线', () =>
    api(`/admin/users/${user.id}/logout`, { method: 'POST' }))
}
onMounted(load)
</script>

<template>
  <section class="users-page">
    <div class="toolbar">
      <el-input v-model="keyword" class="search" size="small" placeholder="搜索账号或姓名" clearable />
      <span class="count">共 {{ users.length }} 个账号，停用 {{ users.filter(u => u.disabled).length }} 个</span>
      <el-button size="small" :icon="Upload" @click="importer.open = true">批量导入</el-button>
      <el-button size="small" type="primary" :icon="Plus" @click="openCreate">新建账号</el-button>
    </div>
    <div class="body">
      <el-table v-loading="loading" :data="shown" size="small" :row-class-name="rowClass">
        <el-table-column prop="username" label="账号" min-width="110" />
        <el-table-column prop="name" label="姓名" min-width="90" />
        <el-table-column label="角色" width="100"><template #default="{ row }">{{ roleText[row.role as ManagedUser['role']] }}</template></el-table-column>
        <el-table-column label="状态" width="110">
          <template #default="{ row }">
            <el-tag v-if="row.disabled" type="info" size="small">已停用</el-tag>
            <el-tag v-else-if="row.must_change_password" type="warning" size="small">待改初始密码</el-tag>
            <el-tag v-else type="success" size="small">正常</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="最近登录" min-width="150"><template #default="{ row }">{{ time(row.last_login_at) }}</template></el-table-column>
        <el-table-column prop="sessions" label="在线设备" width="80" />
        <el-table-column label="操作" min-width="260">
          <template #default="{ row }">
            <el-button link type="primary" size="small" @click="openEdit(row)">编辑</el-button>
            <el-button link type="primary" size="small" :disabled="row.role === 'admin'" @click="openReset(row)">重置密码</el-button>
            <el-button link type="primary" size="small" :disabled="!row.sessions" @click="forceLogout(row)">强制下线</el-button>
            <el-button link :type="row.disabled ? 'primary' : 'danger'" size="small" :disabled="row.role === 'admin'" @click="toggleDisabled(row)">
              {{ row.disabled ? '启用' : '停用' }}
            </el-button>
          </template>
        </el-table-column>
      </el-table>
      <el-button class="events-toggle" link size="small" @click="toggleEvents">{{ showEvents ? '收起操作记录' : '查看操作记录' }}</el-button>
      <el-table v-if="showEvents" :data="events" size="small" empty-text="还没有操作记录">
        <el-table-column label="时间" min-width="150"><template #default="{ row }">{{ time(row.created_at) }}</template></el-table-column>
        <el-table-column prop="actor" label="操作人" min-width="90" />
        <el-table-column label="操作" width="100"><template #default="{ row }">{{ actionText[row.action] || row.action }}</template></el-table-column>
        <el-table-column prop="target" label="对象" min-width="140" />
        <el-table-column prop="detail" label="说明" min-width="140" />
      </el-table>
    </div>

    <el-dialog v-model="editor.open" :title="editor.id ? '编辑账号' : '新建账号'" width="400px">
      <el-form label-width="80px" @submit.prevent>
        <el-form-item label="账号">
          <el-input v-model="editor.username" :disabled="!!editor.id" placeholder="字母、数字、下划线，如 zhangsan" maxlength="40" />
        </el-form-item>
        <el-form-item label="姓名"><el-input v-model="editor.name" maxlength="40" /></el-form-item>
        <el-form-item label="角色">
          <span v-if="editingSuper" class="hint">高级管理员（只能在后台用脚本设置）</span>
          <el-radio-group v-else v-model="editor.role">
            <el-radio value="employee">普通员工</el-radio><el-radio value="manager">管理员</el-radio>
          </el-radio-group>
        </el-form-item>
        <el-form-item v-if="!editor.id" label="初始密码">
          <el-input v-model="editor.password" type="password" show-password autocomplete="new-password" placeholder="至少 8 位，首次登录须修改" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="editor.open = false">取消</el-button>
        <el-button type="primary" :loading="editor.saving" :disabled="!editor.name.trim() || (!editor.id && (!editor.username.trim() || !editor.password))" @click="saveEditor">保存</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="importer.open" title="批量导入员工账号" width="480px">
      <p class="hint">每行一个账号，格式“账号,姓名”，也可从表格直接粘贴两列。导入的都是普通员工，共用下面的初始密码，首次登录各自修改。有任何一行不合格时整批不导入。</p>
      <el-input v-model="importer.text" type="textarea" :rows="8" placeholder="zhangsan,张三&#10;lisi,李四" />
      <p class="hint">识别到 {{ importRows.length }} 行</p>
      <el-input v-model="importer.password" type="password" show-password autocomplete="new-password" placeholder="初始密码，至少 8 位" />
      <template #footer>
        <el-button @click="importer.open = false">取消</el-button>
        <el-button type="primary" :loading="importer.saving" :disabled="!importRows.length || !importer.password" @click="saveImport">导入</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="resetter.open" title="重置密码" width="400px">
      <p class="hint">为 {{ resetter.user?.name }}（{{ resetter.user?.username }}）设置新的初始密码。该账号会立即下线，下次登录须修改密码。</p>
      <el-input v-model="resetter.password" type="password" show-password autocomplete="new-password" placeholder="至少 8 位" />
      <template #footer>
        <el-button @click="resetter.open = false">取消</el-button>
        <el-button type="primary" :loading="resetter.saving" :disabled="!resetter.password" @click="saveReset">重置</el-button>
      </template>
    </el-dialog>
  </section>
</template>

<style scoped>
.users-page { flex: 1; min-height: 0; display: flex; flex-direction: column; background: var(--bg); }
.toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; padding: 12px 16px; background: var(--surface); border-bottom: 1px solid var(--border); font-size: var(--fs-s); color: var(--text-2); }
.toolbar .search { width: 200px; }
.toolbar .count { margin-right: auto; }
.body { flex: 1; min-height: 0; overflow: auto; padding: 12px 16px 24px; display: grid; align-content: start; gap: 12px; }
.body :deep(.off) { color: var(--text-3); }
.events-toggle { justify-self: start; }
.hint { margin: 0 0 10px; font-size: var(--fs-s); color: var(--text-2); line-height: 1.6; }
</style>
