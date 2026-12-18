import type { Rating } from './answerFeedback'

/** must_change_password：仍在用初始密码，须先改密码才能使用其他功能。 */
export interface User { id: string; username: string; name: string; role: string; must_change_password: boolean }
/** 制度来源：同一文件同一页一条；nodes 是本轮回答在该页检索或读取过的段落（阅读单元节点 ID）。 */
export interface DocumentSource { kind: 'document'; id: string; title: string; page: number; nodes: string[] }
export interface ExperienceSource { kind: 'experience'; id: string; title: string }
export type Source = DocumentSource | ExperienceSource
/**
 * 一次工具调用；input 是查了什么，result 是结果摘要，两者只用于展示检索过程。
 * note 是模型调用这一步前说的话（如“我先查一下…”），属于处理过程，不算正文；旧会话没有。
 */
export interface Tool {
  id: string; name: string; status: string; note?: string
  input: { queries?: string[]; keywords?: string[]; columns?: string[]; query?: string; scope?: string; page?: number; pages?: number[]; question?: string }
  result?: {
    items?: number; documents?: number; experiences?: number; total?: number; rows?: number
    title?: string; path?: string[]; pages?: number[]; images?: number; experience?: string; answer?: string
  }
}
/** note 只在生成中出现：模型开始调用工具时，已说的话从正文移到这里，工具步骤到达后再挂到该步上。 */
/** images：提问附带的图片，保存后是图片 ID，刚发送尚未保存时是本地 data URI。 */
export interface Message { role: string; text: string; tools?: Tool[]; sources?: Source[]; note?: string; images?: string[] }
export interface Question { id: string; question: string; options?: string[] | null }
/** feedback：本人对各条回答的赞踩，键是回答在 transcript 中的位置；会话列表接口不带。 */
export interface Conversation {
  id: string; title: string; status: string; updated_at: string; transcript: Message[]; pending: Question[]; error: string
  feedback: Record<number, Rating>
  /** 已归档：侧边栏放进“已归档”分组；在里面继续提问会自动取消归档。 */
  archived: boolean
}
/** folder_id 为所在目录，null 表示根目录。 */
/** 人工校验状态：none 未校验、done 已校验、stale 校验后重建过索引（待复核）；只有管理员拿得到。
 * Document.outdated（也只有管理员拿得到）：索引按旧版切分规则建立，可以照常使用，选中后可重建。 */
export interface Review { state: 'none' | 'done' | 'stale'; at?: string; by?: string }
export interface Document { id: string; folder_id: string | null; title: string; filename: string; preview: string; created_at: string; page_count: number; chunk_count: number; match_page?: number; review?: Review; outdated?: boolean; kind: DocumentKind }
/** 文件类型，决定切分规则：正式制度按公文格式，手册指南另认问答体的编号问句小标题。 */
export type DocumentKind = 'regulation' | 'handbook'
export const DOCUMENT_KINDS: Record<DocumentKind, string> = { regulation: '正式制度', handbook: '手册指南' }

/** 填表模板：管理员标出的空白表格页；document_title 只在全部模板列表里有。 */
export interface FormTemplate {
  id: string; document_id: string; first_page: number; last_page: number; name: string; attachment: string
  fields: string[]; updated_at: string; updated_by: string; document_title?: string
}
/** 资料库目录；parent_id 为 null 表示在根目录下。 */
export interface Folder { id: string; parent_id: string | null; name: string }

/** 后端的错误说明：普通错误是一句话，字段校验错误是列表，取第一条的提示。 */
function detailText(detail: unknown) {
  if (typeof detail === 'string') return detail
  const first = Array.isArray(detail) ? detail[0]?.msg : ''
  return typeof first === 'string' ? first.replace(/^Value error, /, '') : ''
}

let session = new AbortController()
export const sessionSignal = () => session.signal
export function cancelSessionRequests() {
  const previous = session
  session = new AbortController()
  previous.abort()
}

export function isAbortError(error: unknown) {
  return error instanceof Error && error.name === 'AbortError'
}

async function readResponse<T>(path: string, response: Response, signal: AbortSignal): Promise<T> {
  // 非 2xx 的响应体可能不是 JSON，此时按状态码报错。
  const data = await response.json().catch(error => {
    if (response.ok) throw error
    return null
  })
  // 已完整收到的响应体不受中止影响，所以读完后再核对一次：会话结束后的结果一律按中止处理。
  signal.throwIfAborted()
  // 只有需要有效登录的请求才会触发全局过期。登录与启动时的身份探测自行处理 401。
  if (response.status === 401 && path !== '/login' && path !== '/me' && path !== '/password') {
    window.dispatchEvent(new Event('session-expired'))
    // 过期处理已清空会话、中止本信号；按中止结束，调用方不再弹错误提示。
    signal.throwIfAborted()
  }
  if (!response.ok) throw new Error(detailText(data?.detail) || `请求失败（${response.status}）`)
  return data
}

export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const signal = init.signal ? AbortSignal.any([session.signal, init.signal]) : session.signal
  const response = await fetch('/api' + path, {
    ...init, signal,
    headers: init.body instanceof FormData ? init.headers : { 'Content-Type': 'application/json', ...init.headers },
  })
  return readResponse<T>(path, response, signal)
}

/** 聊天 SSE 推送的事件；done 或 error 表示本轮结束。 */
export type StreamEvent =
  | { type: 'delta'; text: string }
  | { type: 'note'; text: string }
  | ({ type: 'tool' } & Tool)
  | ({ type: 'source' } & Source)
  | { type: 'error'; message: string }
  | { type: 'done' }

export async function streamTurn(id: string, body: unknown, receive: (event: StreamEvent) => void) {
  const path = `/conversations/${id}/turn`
  const signal = session.signal
  const response = await fetch('/api' + path, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal,
  })
  if (!response.ok) { await readResponse(path, response, signal); return }
  const reader = response.body!.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  let terminal = false
  try {
    while (true) {
      const { value, done } = await reader.read()
      // 流已全部收到时中止不会让读取失败，缓冲里的旧事件仍会读出，需在此丢弃。
      signal.throwIfAborted()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      let end: number
      while ((end = buffer.indexOf('\n\n')) !== -1) {
        const frame = buffer.slice(0, end)
        buffer = buffer.slice(end + 2)
        if (frame.startsWith('data: ')) {
          const event = JSON.parse(frame.slice(6)) as StreamEvent
          terminal ||= event.type === 'done' || event.type === 'error'
          receive(event)
        }
      }
    }
    if (!terminal) throw new Error('连接中断，请重新加载会话查看状态')
  } finally { reader.releaseLock() }
}
