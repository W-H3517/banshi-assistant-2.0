import { defineStore } from 'pinia'
import { api, type Document, type Folder } from '../api'

export const useLibraryStore = defineStore('library', {
  state: () => ({
    /** 当前列表：有搜索词时是搜索结果，否则是全部制度。 */
    documents: [] as Document[],
    /** 全部现存制度的 ID，用于判断历史引用是否已失效。 */
    availableIds: [] as string[],
    /** 全部现存制度（不受搜索影响），用于统计目录里有什么。 */
    all: [] as Document[],
    folders: [] as Folder[],
    search: '',
  }),
  getters: {
    /** 目录 ID → 从根开始的完整路径，如“人事/考勤”。 */
    paths(state) {
      const byId = new Map(state.folders.map(folder => [folder.id, folder]))
      const paths = new Map<string, string>()
      const path = (id: string): string => {
        if (!paths.has(id)) {
          const folder = byId.get(id)!
          paths.set(id, folder.parent_id ? `${path(folder.parent_id)}/${folder.name}` : folder.name)
        }
        return paths.get(id)!
      }
      for (const folder of state.folders) path(folder.id)
      return paths
    },
  },
  actions: {
    async load() {
      const [all, folders] = await Promise.all([api<Document[]>('/documents'), api<Folder[]>('/folders')])
      const documents = this.search.trim()
        ? await api<Document[]>('/documents?q=' + encodeURIComponent(this.search))
        : all
      this.availableIds = all.map(doc => doc.id)
      this.all = all
      this.folders = folders
      this.documents = documents
    },
  },
})
