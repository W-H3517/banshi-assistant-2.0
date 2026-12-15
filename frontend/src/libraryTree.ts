import type { Document, Folder } from './api'

export const ROOT = 'root'
export interface TreeNode { key: string; label: string; folder?: Folder; doc?: Document; children?: TreeNode[] }

/** 目录树：根节点下先列目录再列制度，各自按名称排序；keep 为假的制度不列，没有制度可列的目录也不列（筛选时用）。 */
export function buildTree(folders: Folder[], documents: Document[], keep?: (doc: Document) => boolean): TreeNode[] {
  const byName = (a: { label: string }, b: { label: string }) => a.label.localeCompare(b.label, 'zh-CN')
  const children = (parent: string | null): TreeNode[] => [
    ...folders.filter(folder => folder.parent_id === parent)
      .map(folder => ({ key: folder.id, label: folder.name, folder, children: children(folder.id) }))
      .filter(node => !keep || node.children.length > 0).sort(byName),
    ...documents.filter(doc => doc.folder_id === parent && (!keep || keep(doc)))
      .map(doc => ({ key: doc.id, label: doc.title, doc })).sort(byName),
  ]
  return [{ key: ROOT, label: '全部制度', children: children(null) }]
}

/** 制度按目录树从上到下的顺序。 */
export function documentOrder(nodes: TreeNode[]): Document[] {
  return nodes.flatMap(node => node.doc ? [node.doc] : documentOrder(node.children ?? []))
}

/** 管理员的筛选：全部、未校验、待复核（校验后重建过索引）、旧版索引（按旧版切分规则建立）。 */
export type ReviewFilter = 'all' | 'none' | 'stale' | 'outdated'

/** 制度是否符合筛选条件。 */
export function matches(doc: Document, filter: ReviewFilter) {
  return filter === 'all' || (filter === 'outdated' ? !!doc.outdated : doc.review?.state === filter)
}
