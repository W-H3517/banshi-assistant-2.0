<script setup lang="ts">
import { computed } from 'vue'
import { useRouter } from 'vue-router'
import { FolderAdd, FolderRemove, Loading } from '@element-plus/icons-vue'
import type { Conversation } from '../api'
import { guard } from '../feedback'
import { useChatStore } from '../stores/chat'

/** 侧边栏里的一条对话：点开对话，悬停时可归档或取消归档。 */
const props = defineProps<{ conversation: Conversation }>()
const router = useRouter()
const chat = useChatStore()
const c = computed(() => props.conversation)
/** 本页生成中或排队中的对话以内存里的对象为准（标题先按第一句显示，继续提问时已取消归档）。 */
const live = computed(() => chat.live[c.value.id])
const title = computed(() => live.value?.title ?? c.value.title)
const archived = computed(() => live.value?.archived ?? c.value.archived)
</script>

<template>
  <div class="item" :class="{ on: chat.current?.id === c.id }">
    <button class="open" type="button" :title="title" @click="router.push({ name: 'chat', params: { id: c.id } })">
      <span>{{ title }}</span>
      <small v-if="chat.queued.includes(c.id)" class="state">排队中</small>
      <el-icon v-else-if="live" class="state is-loading" title="正在生成"><Loading /></el-icon>
      <i v-else-if="chat.unseen.includes(c.id)" class="dot unseen" title="有新回答"></i>
      <i v-else-if="c.status === 'waiting'" class="dot" title="等待你的回答"></i>
    </button>
    <!-- 生成中、排队中的对话要等这一轮结束才能归档。 -->
    <button
      v-if="!live" class="act" type="button" :title="archived ? '取消归档' : '归档'" :aria-label="archived ? '取消归档' : '归档'"
      @click="guard(() => chat.archive(c.id, !archived))"
    ><el-icon><FolderRemove v-if="archived" /><FolderAdd v-else /></el-icon></button>
  </div>
</template>

<style scoped>
.item { position: relative; display: flex; align-items: center; border-radius: var(--radius-s); }
.item:hover { background: var(--hover-fill); }
.item.on { background: var(--selected-fill); }
.open { flex: 1; min-width: 0; display: flex; align-items: center; gap: 8px; height: 34px; padding: 0 10px; border: 0; background: none; font-size: var(--fs-s); color: var(--text-2); text-align: left; }
.item.on .open { color: var(--text); }
.open span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.dot { flex-shrink: 0; width: 7px; height: 7px; margin-left: auto; border-radius: 50%; background: var(--warn); }
.dot.unseen { background: var(--primary); }
.state { flex-shrink: 0; margin-left: auto; font-size: var(--fs-xs); color: var(--text-3); }
/* 归档按钮只在悬停或键盘聚焦时出现；触屏没有悬停，一直显示。 */
.act { display: none; flex-shrink: 0; width: 28px; height: 28px; margin-right: 3px; padding: 0; border: 0; border-radius: var(--radius-s); background: none; font-size: 15px; color: var(--text-3); place-items: center; }
.act:hover { background: var(--surface); color: var(--primary); }
.item:hover .act, .item:focus-within .act { display: grid; }
@media (hover: none) { .act { display: grid; } }
</style>
