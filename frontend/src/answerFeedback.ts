import type { Source, Tool } from './api'

/** 点踩原因：代码存库，名称与后端 backend/feedback.py 的 REASONS 一致。 */
export const reasonText = {
  off_topic: '答非所问',
  wrong_fact: '条款或金额说错',
  bad_citation: '依据不对或没给依据',
  incomplete: '回答不完整',
  missed: '库里有但说没找到',
  unclear: '太长或看不懂',
  other: '其他',
} as const
export type Reason = keyof typeof reasonText
export const reasons = Object.keys(reasonText) as Reason[]

/** 员工对一条回答的反馈。 */
export interface Rating { rating: 'up' | 'down'; reasons: Reason[]; comment: string }

export type FeedbackStatus = 'new' | 'done' | 'ignored'
export const feedbackStatusText: Record<FeedbackStatus, string> = { new: '待处理', done: '已处理', ignored: '不处理' }
export const feedbackStatusType: Record<FeedbackStatus, 'warning' | 'success' | 'info'> = { new: 'warning', done: 'success', ignored: 'info' }

/** 管理员列表里的一条反馈。 */
export interface FeedbackSummary {
  id: string; created_at: string; user_name: string; rating: Rating['rating']; reasons: Reason[]
  question: string; model: string; status: FeedbackStatus; withdrawn: boolean
}
/** 管理员看到的完整反馈：反馈时保存的问答快照。 */
export interface FeedbackDetail extends FeedbackSummary {
  conversation_id: string; message_index: number; comment: string; answer: string
  context: { role: string; text: string }[]; sources: Source[]; tools: Tool[]
  prompt_version: string; index_version: string; admin_note: string; updated_at: string
}
export interface FeedbackPage {
  total: number; page_size: number; items: FeedbackSummary[]
  stats: { up: number; down: number; pending: number }
  models: string[]; prompt_versions: string[]
}
