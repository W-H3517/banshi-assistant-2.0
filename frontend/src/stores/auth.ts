import { defineStore } from 'pinia'
import { api, type User } from '../api'

export const useAuthStore = defineStore('auth', {
  state: () => ({
    user: null as User | null,
    /** 是否已向后端确认过登录状态；路由守卫据此只确认一次。 */
    restored: false,
    modelReady: true,
    /** 当前模型能否随提问附带图片，以及一次最多几张。 */
    imageInput: false,
    maxImages: 0,
  }),
  getters: {
    /** 管理员或高级管理员：管理工作台、经验审核、回答反馈。 */
    isStaff: state => state.user?.role === 'admin' || state.user?.role === 'manager',
    /** 高级管理员：另可管理用户。 */
    isSuper: state => state.user?.role === 'admin',
    roleText: state => ({ admin: '高级管理员', manager: '管理员' } as Record<string, string>)[state.user?.role ?? ''] ?? '普通员工',
  },
  actions: {
    async restore() {
      try { this.user = await api<User>('/me') } catch { /* 未登录时进入登录页。 */ }
      finally { this.restored = true }
    },
    async login(username: string, password: string) {
      this.user = await api<User>('/login', { method: 'POST', body: JSON.stringify({ username, password }) })
    },
    async changePassword(oldPassword: string, newPassword: string) {
      this.user = await api<User>('/password', {
        method: 'POST', body: JSON.stringify({ old_password: oldPassword, new_password: newPassword }),
      })
    },
    async logout() {
      await api('/logout', { method: 'POST' })
    },
    async checkModel() {
      const health = await api<{ model_configured: boolean; image_input: boolean; max_images: number }>('/health')
      this.modelReady = health.model_configured
      this.imageInput = health.image_input
      this.maxImages = health.max_images
    },
  },
})
