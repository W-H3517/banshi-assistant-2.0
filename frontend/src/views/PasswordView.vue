<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { isAbortError } from '../api'
import { clearSession } from '../session'
import { useAuthStore } from '../stores/auth'

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
/** 仍在用初始密码：不改完不能离开本页。 */
const forced = computed(() => !!auth.user?.must_change_password)
const oldPassword = ref('')
const newPassword = ref('')
const confirm = ref('')
const saving = ref(false)
const error = ref('')

function back() {
  const redirect = typeof route.query.redirect === 'string' ? route.query.redirect : ''
  return router.replace(redirect.startsWith('/') && !redirect.startsWith('/password') ? redirect : { name: 'chat' })
}
async function submit() {
  if (saving.value) return
  if (newPassword.value !== confirm.value) { error.value = '两次输入的新密码不一致'; return }
  saving.value = true; error.value = ''
  try {
    await auth.changePassword(oldPassword.value, newPassword.value)
    ElMessage.success('密码已修改，其他设备上的登录已退出')
    await back()
  } catch (e) { if (!isAbortError(e)) error.value = (e as Error).message }
  finally { saving.value = false }
}
async function logout() {
  try { await auth.logout() } finally {
    clearSession()
    await router.replace({ name: 'login' })
  }
}
</script>

<template>
  <main class="page">
    <form class="card" @submit.prevent="submit">
      <h2>修改密码</h2>
      <p class="lead">{{ forced ? '你正在使用初始密码，请先设置自己的密码再继续使用。' : `当前账号：${auth.user?.name}（${auth.user?.username}）` }}</p>
      <label for="old">{{ forced ? '初始密码' : '原密码' }}</label>
      <el-input id="old" v-model="oldPassword" size="large" type="password" show-password autocomplete="current-password" />
      <label for="new">新密码</label>
      <el-input id="new" v-model="newPassword" size="large" type="password" show-password autocomplete="new-password" />
      <label for="confirm">再输入一次</label>
      <el-input id="confirm" v-model="confirm" size="large" type="password" show-password autocomplete="new-password" />
      <p class="hint">至少 8 位，不能与账号相同，不能使用初始测试密码。修改后其他设备上的登录会退出。</p>
      <p v-if="error" class="error" role="alert">{{ error }}</p>
      <el-button class="submit" type="primary" size="large" native-type="submit" :loading="saving"
                 :disabled="!oldPassword || !newPassword || !confirm">确认修改</el-button>
      <el-button v-if="forced" class="secondary" link @click="logout">退出登录</el-button>
      <el-button v-else class="secondary" link @click="back">返回</el-button>
    </form>
  </main>
</template>

<style scoped>
.page { min-height: 100dvh; display: grid; place-items: center; padding: 24px; background: var(--sidebar); color: var(--text); font-size: var(--fs); }
.card { width: min(400px, 100%); display: flex; flex-direction: column; padding: 32px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--surface); }
h2 { margin: 0; font-size: 22px; font-weight: 600; }
.lead { margin: 8px 0 20px; color: var(--text-2); font-size: var(--fs-s); line-height: 1.6; }
label { margin: 14px 0 6px; font-size: var(--fs-s); font-weight: 600; }
.hint { margin: 12px 0 0; color: var(--text-3); font-size: var(--fs-xs); line-height: 1.6; }
.error { margin: 12px 0 0; color: var(--danger); font-size: var(--fs-s); }
.submit { margin-top: 20px; width: 100%; }
.secondary { margin: 12px auto 0 !important; }
</style>
