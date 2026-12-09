import { defineStore } from 'pinia'
import { api } from '../api'

export const useExperienceStore = defineStore('experiences', {
  state: () => ({
    /** 已发布经验用到的全部标签，供填写标签时选择。 */
    tags: [] as string[],
    /** 全部已发布经验的 ID，用于判断历史引用是否已下架。 */
    availableIds: [] as string[],
  }),
  actions: {
    /** 只取 ID 和标签，不取正文；经验页的列表由经验页自己按筛选条件加载。 */
    async refresh() {
      const result = await api<{ ids: string[]; tags: string[] }>('/experiences/ids')
      this.tags = result.tags
      this.availableIds = result.ids
    },
  },
})
