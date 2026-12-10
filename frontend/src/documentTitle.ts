/** 制度显示名的辅助：悬停提示与“建议名”。 */
import type { Document } from './api'

/** 悬停显示完整显示名；与原始文件名不同时附上原始文件名。 */
export function docTip(doc: Pick<Document, 'title' | 'filename'>) {
  const stem = doc.filename.replace(/\.pdf$/i, '')
  return stem === doc.title ? doc.title : `${doc.title}\n原始文件名：${doc.filename}`
}

/**
 * 建议名：只处理“关于印发/发布《××》的通知”这类发文外壳，取书名号里的名称；
 * 其他情况不给建议，由管理员自己填写。
 */
export function suggestTitle(filename: string) {
  const stem = filename.replace(/\.pdf$/i, '').trim()
  const match = /^.*?关于(?:印发|发布|修订|修改|下发|转发|颁布)[^《]*《([^》]+)》.*?(?:的)?通知.*$/.exec(stem)
  return match ? match[1]!.trim() : ''
}
