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
    /** 制度 ID → 当前显示名：历史回答里的引用也显示改后的名称。 */
    titles(state) {
      return new Map(state.all.map(doc => [doc.id, doc.title]))
    },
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
    /** 只取制度清单：聊天和反馈页用它判断引用是否失效，侧栏显示份数。 */
    async loadDocuments() {
      const all = await api<Document[]>('/documents')
      this.availableIds = all.map(doc => doc.id)
      this.all = all
      if (!this.search.trim()) this.documents = all
    },
    /** 知识库页用：制度清单、目录树，有搜索词时再取搜索结果。 */
    async load() {
      const [, folders] = await Promise.all([this.loadDocuments(), api<Folder[]>('/folders')])
      this.folders = folders
      if (this.search.trim()) this.documents = await api<Document[]>('/documents?q=' + encodeURIComponent(this.search))
    },
  },
})
