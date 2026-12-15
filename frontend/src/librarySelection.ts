import { computed, ref } from 'vue'
import type { Document, Folder } from './api'

/** 勾选的制度和目录：勾选目录代表它下面的全部内容，document_ids 是单独勾选的制度。与后端的勾选约定一致。 */
export interface Selection { document_ids: string[]; folder_ids: string[] }

/**
 * 制度库的勾选状态。目录在 folders 里表示整个目录都选中；勾上目录会连带勾上下面的全部内容，
 * 下面的内容全勾上时目录也随之勾上，取消任何一项则它的各级上级目录不再算全选。
 */
export function useLibrarySelection(source: () => { folders: Folder[]; documents: Document[] }) {
  const docs = ref(new Set<string>())
  const folders = ref(new Set<string>())
  const byId = computed(() => new Map(source().folders.map(folder => [folder.id, folder])))
  const childFolders = computed(() => {
    const map = new Map<string | null, string[]>()
    for (const folder of source().folders) map.set(folder.parent_id, [...map.get(folder.parent_id) ?? [], folder.id])
    return map
  })
  const childDocs = computed(() => {
    const map = new Map<string | null, string[]>()
    for (const doc of source().documents) map.set(doc.folder_id, [...map.get(doc.folder_id) ?? [], doc.id])
    return map
  })

  /** 目录下各级的目录和制度。 */
  function descendants(folderId: string) {
    const dirs = [folderId]
    for (const dir of dirs) dirs.push(...childFolders.value.get(dir) ?? [])
    return { dirs, docs: dirs.flatMap(dir => childDocs.value.get(dir) ?? []) }
  }
  /** 从 parent 起往上，按下面是否全选重新判断各级目录。 */
  function settle(parent: string | null) {
    while (parent) {
      const full = (childFolders.value.get(parent) ?? []).every(id => folders.value.has(id))
        && (childDocs.value.get(parent) ?? []).every(id => docs.value.has(id))
      if (full) folders.value.add(parent)
      else folders.value.delete(parent)
      parent = byId.value.get(parent)!.parent_id
    }
  }
  function set(kind: 'document' | 'folder', id: string, on: boolean) {
    if (kind === 'document') {
      if (on) docs.value.add(id)
      else docs.value.delete(id)
      settle(source().documents.find(doc => doc.id === id)!.folder_id)
      return
    }
    const below = descendants(id)
    for (const dir of below.dirs) on ? folders.value.add(dir) : folders.value.delete(dir)
    for (const doc of below.docs) on ? docs.value.add(doc) : docs.value.delete(doc)
    settle(byId.value.get(id)!.parent_id)
  }

  /** 部分选中的目录：自己没全选，但下面有选中的内容。 */
  const partial = computed(() => {
    const result = new Set<string>()
    const mark = (parent: string | null) => {
      while (parent && !result.has(parent)) { result.add(parent); parent = byId.value.get(parent)!.parent_id }
    }
    for (const id of docs.value) mark(source().documents.find(doc => doc.id === id)?.folder_id ?? null)
    for (const id of folders.value) mark(byId.value.get(id)?.parent_id ?? null)
    for (const id of folders.value) result.delete(id)
    return result
  })
  /** 提交给后端的勾选：只取最上层的目录，以及不在已选目录里的制度。 */
  const value = computed<Selection>(() => ({
    folder_ids: [...folders.value].filter(id => !folders.value.has(byId.value.get(id)!.parent_id ?? '')),
    document_ids: [...docs.value].filter(id => {
      const folder = source().documents.find(doc => doc.id === id)!.folder_id
      return !folder || !folders.value.has(folder)
    }),
  }))
  const empty = computed(() => !docs.value.size && !folders.value.size)

  /** 资料库刷新后去掉已不存在的项。 */
  function prune() {
    const docIds = new Set(source().documents.map(doc => doc.id))
    docs.value = new Set([...docs.value].filter(id => docIds.has(id)))
    folders.value = new Set([...folders.value].filter(id => byId.value.has(id)))
  }
  function clear() { docs.value = new Set(); folders.value = new Set() }

  return { docs, folders, partial, value, empty, set, prune, clear }
}
export type LibrarySelection = ReturnType<typeof useLibrarySelection>
