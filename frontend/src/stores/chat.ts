import { defineStore } from 'pinia'
import { api, type Conversation, type Message } from '../api'

/** 同时生成的对话数上限。每个生成中的回答占一条连接，浏览器对同一网址最多开 6 条（各标签页共用），
 *  超过后整个页面的其他请求都会卡住，所以第 4 个起排队，等有一个答完再自动开始。 */
export const MAX_PARALLEL = 3

/** 排队中的一轮在等的“开始/取消”信号，按会话 ID。true 开始，false 已取消。 */
const starters = new Map<string, (start: boolean) => void>()

export const useChatStore = defineStore('chat', {
  state: () => ({
    conversations: [] as Conversation[],
    current: null as Conversation | null,
    /** 本页面正在接收或排队的会话：回答实时写进这些内存里的对象，切走再切回来仍能看到。按会话 ID。 */
    live: {} as Record<string, Conversation>,
    /** 正在接收流式回答的会话 ID，最多 MAX_PARALLEL 个。 */
    streaming: [] as string[],
    /** 排队等待开始的会话 ID，先发先开始。 */
    queued: [] as string[],
    /** 在后台答完、还没打开看的会话 ID。 */
    unseen: [] as string[],
    /** 正在退出登录：期间不发起新的一轮，也不提示由退出引起的停止。 */
    signingOut: false,
    draft: '',
    /** 输入框里待发送的图片（已压缩的 data URI）。 */
    draftImages: [] as string[],
    /** 对助手追问的回答，按问题 ID 存放（只属于当前会话，切换会话时清空）。 */
    answers: {} as Record<string, string>,
    /** 本页发起、已开始生成（排完队）的一轮的开始时间（毫秒），按会话 ID；用来显示已等了多少秒。 */
    startedAt: {} as Record<string, number>,
  }),
  getters: {
    messages: (state): Message[] => state.current?.transcript || [],
    /** 当前会话正在生成或排队：同一会话里一问一答，要等这一轮结束才能再问。 */
    busy: state => state.current?.status === 'running',
    /** 当前会话的这一轮还在排队。 */
    waitingInQueue: state => Boolean(state.current && state.queued.includes(state.current.id)),
    readyAnswers: state => state.current?.pending.every(q => state.answers[q.id]?.trim()),
  },
  actions: {
    async list() {
      this.conversations = await api<Conversation[]>('/conversations')
    },
    async open(id: string) {
      // 本页正在生成或排队的会话直接用内存里的对象，后端此时还没有这一轮的内容。
      this.current = this.live[id] ?? await api<Conversation>(`/conversations/${id}`)
      this.unseen = this.unseen.filter(item => item !== id)
      this.draft = ''; this.draftImages = []; this.answers = {}
    },
    startNew() {
      this.current = null; this.draft = ''; this.draftImages = []; this.answers = {}
    },
    /** 归档或取消归档；生成中、排队中的对话不能归档（侧边栏不给按钮，后端也会拒绝）。 */
    async archive(id: string, archived: boolean) {
      await api(`/conversations/${id}/archive`, { method: 'POST', body: JSON.stringify({ archived }) })
      if (this.current?.id === id) this.current.archived = archived
      await this.list()
    },
    /** 等轮到这个会话开始生成：有空位立即开始，否则排队。返回 false 表示排队期间被取消。 */
    waitTurn(id: string): Promise<boolean> {
      if (this.streaming.length < MAX_PARALLEL) {
        this.streaming.push(id)
        return Promise.resolve(true)
      }
      this.queued.push(id)
      return new Promise(resolve => starters.set(id, resolve))
    },
    /** 一轮生成结束，让出位置给排在最前面的会话。 */
    release(id: string) {
      this.streaming = this.streaming.filter(item => item !== id)
      const next = this.queued.shift()
      if (!next) return
      this.streaming.push(next)
      starters.get(next)?.(true)
      starters.delete(next)
    },
    cancelQueued(id: string) {
      this.queued = this.queued.filter(item => item !== id)
      starters.get(id)?.(false)
      starters.delete(id)
    },
    async stop(conversationId?: string) {
      const id = conversationId ?? this.current?.id
      if (!id) return
      if (this.queued.includes(id)) { this.cancelQueued(id); return }
      await api(`/conversations/${id}/stop`, { method: 'POST' })
      // 本页正在接收的流结束后会自行刷新；其余情况（如刷新页面后停止）在这里取回最新状态。
      if (!this.live[id] && this.current?.id === id) {
        const current = await api<Conversation>(`/conversations/${id}`)
        if (this.current?.id === id) this.current = current
      }
    },
    /** 退出登录前：取消所有排队，停止本页所有生成中的会话，以及当前打开的、在别处生成中的会话。 */
    async stopAll() {
      for (const id of [...this.queued]) this.cancelQueued(id)
      const ids = new Set(this.streaming)
      if (this.busy && this.current) ids.add(this.current.id)
      await Promise.all([...ids].map(id => api(`/conversations/${id}/stop`, { method: 'POST' })))
    },
  },
})
