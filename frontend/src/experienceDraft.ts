/** 回答里模型起草的经验：成对的“经验：…”“标签：…”两行，在聊天页显示成可编辑、可提交的经验卡片。 */
export interface ExperienceDraft { text: string; tags: string[] }

// 容忍模型加的列表符号、加粗和半角冒号，如“- **经验**: …”。
const LINE = /^\s*(?:[-*+]\s+|\d+[.、)]\s*)?\**\s*(经验|标签)\s*\**\s*[:：]\s*\**\s*(.*?)\s*\**\s*$/

function splitTags(value: string) {
  const tags = value.split(/[、,，;；/|]+/).map(tag => tag.replace(/^[#＃\s]+|\s+$/g, '')).filter(Boolean)
  return [...new Set(tags)].filter(tag => tag.length <= 30).slice(0, 8)
}

/** 找出回答里的经验草稿，并返回去掉这些行后的正文（卡片替代原来的两行文字）。
 * 只认“经验”行后面紧跟（中间可隔空行）“标签”行的成对写法，单独出现的“经验：”不当草稿。 */
export function parseExperienceDrafts(answer: string): { body: string; drafts: ExperienceDraft[] } {
  const lines = answer.split('\n')
  const drafts: ExperienceDraft[] = []
  const drop = new Set<number>()
  for (let i = 0; i < lines.length; i++) {
    const head = lines[i]!.match(LINE)
    if (head?.[1] !== '经验' || !head[2]) continue
    let j = i + 1
    while (j < lines.length && !lines[j]!.trim()) j++
    const tail = lines[j]?.match(LINE)
    if (tail?.[1] !== '标签') continue
    drafts.push({ text: head[2], tags: splitTags(tail[2] || '') })
    for (let k = i; k <= j; k++) drop.add(k)
    i = j
  }
  if (!drafts.length) return { body: answer, drafts }
  const body = lines.filter((_, n) => !drop.has(n)).join('\n').replace(/\n{3,}/g, '\n\n').trim()
  return { body, drafts }
}
