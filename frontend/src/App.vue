<script setup lang="ts">
import { onMounted, onUnmounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { clearSession } from './session'
import { useAuthStore } from './stores/auth'
import Watermark from './components/Watermark.vue'

const router = useRouter()
const route = useRoute()
const ready = ref(false)
const auth = useAuthStore()

/** 登录过期：回到登录页并提示，重新登录后回到原来的页面。 */
function expire() {
  const redirect = route.name === 'login' ? undefined : route.fullPath
  clearSession()
  void router.replace({ name: 'login', query: { expired: '1', ...(redirect ? { redirect } : {}) } })
}
onMounted(async () => {
  window.addEventListener('session-expired', expire)
  await router.isReady()
  ready.value = true
})
onUnmounted(() => window.removeEventListener('session-expired', expire))
</script>

<template>
  <div v-if="!ready" class="loading-screen">正在打开办事助手…</div>
  <RouterView v-else />
  <Watermark v-if="auth.user && auth.user.role !== 'admin'" />
</template>
