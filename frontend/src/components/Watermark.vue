<script setup lang="ts">
/** 除高级管理员外，登录后的每个页面都铺一层淡水印：本人姓名、账号和当前时间。 */
import { computed, onUnmounted, ref } from 'vue'
import { useAuthStore } from '../stores/auth'

const auth = useAuthStore()
const now = ref(new Date())
const timer = window.setInterval(() => { now.value = new Date() }, 30_000)
onUnmounted(() => window.clearInterval(timer))

const pad = (n: number) => String(n).padStart(2, '0')
const text = computed(() => {
  const user = auth.user!
  const d = now.value
  return `${user.name} ${user.username} ${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
})
const escape = (value: string) => value.replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`)
/** 一块 520×260 的平铺图，两条斜排文字各绕自己中心旋转、上下错开，铺满后不成竖列，也不会被图块边缘截断。 */
const background = computed(() => {
  const line = escape(text.value)
  const item = (x: number, y: number) => `<text x="${x}" y="${y}" text-anchor="middle" transform="rotate(-24 ${x} ${y})">${line}</text>`
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="520" height="260">`
    + `<g fill="rgba(110,110,110,0.13)" font-size="14" font-family="sans-serif">${item(130, 70)}${item(390, 195)}</g></svg>`
  return `url("data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}")`
})
</script>

<template>
  <div class="watermark" aria-hidden="true" :style="{ backgroundImage: background }" />
</template>

<style scoped>
/* 盖在所有内容（包括弹窗）上方，不挡点击和选字。 */
.watermark { position: fixed; inset: 0; z-index: 9999; pointer-events: none; background-repeat: repeat; }
</style>
