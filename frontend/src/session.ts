import { cancelSessionRequests } from './api'
import { useAuthStore } from './stores/auth'
import { useChatStore } from './stores/chat'
import { useExperienceStore } from './stores/experiences'
import { useLibraryStore } from './stores/library'

/** 登录后加载各页共用的轻量数据：会话列表、制度清单、已发布经验的 ID 和标签、模型状态。
 *  目录树、经验正文等由用到它们的页面自己加载。 */
export async function loadWorkspace() {
  await Promise.all([useChatStore().list(), useLibraryStore().loadDocuments(), useExperienceStore().refresh()])
  await useAuthStore().checkModel()
}

/** 退出登录或登录过期时清空本地的用户数据。 */
export function clearSession() {
  cancelSessionRequests()
  useAuthStore().user = null
  // 排队中的几轮在等开始信号，先取消，免得一直挂着。
  const chat = useChatStore()
  for (const id of [...chat.queued]) chat.cancelQueued(id)
  chat.$reset()
  useLibraryStore().$reset()
  useExperienceStore().$reset()
}
