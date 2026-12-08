/** 上传前在浏览器里预检 PDF：算内容指纹、读页数，不渲染页面。后端解析前会按同一上限再查一次。 */
import { sha256 } from 'js-sha256'
import { getDocument, GlobalWorkerOptions } from 'pdfjs-dist'
import workerUrl from 'pdfjs-dist/build/pdf.worker.min.mjs?url'

GlobalWorkerOptions.workerSrc = workerUrl

/** digest 为文件内容的 SHA-256，与后端查重用的指纹相同。 */
export type PdfCheck = { digest: string } & ({ pages: number } | { problem: 'encrypted' | 'broken' })

export async function checkPdf(file: File): Promise<PdfCheck> {
  const data = new Uint8Array(await file.arrayBuffer())
  // 浏览器自带的 crypto.subtle 只在 HTTPS 或 localhost 下可用，内网按 IP 访问时用不了，所以用 JS 实现。
  // 须在交给 PDF.js 之前计算：PDF.js 会把数据转交给 worker，之后这里读不到。
  const digest = sha256(data)
  // 与后端一致：文件须以 %PDF- 开头，PDF.js 对此更宽松。
  if (new TextDecoder().decode(data.subarray(0, 5)) !== '%PDF-') return { digest, problem: 'broken' }
  const task = getDocument({ data, wasmUrl: '/pdfjs/wasm/' })
  try {
    return { digest, pages: (await task.promise).numPages }
  } catch (error) {
    return { digest, problem: (error as Error).name === 'PasswordException' ? 'encrypted' : 'broken' }
  } finally {
    await task.destroy()
  }
}

/** 按 limit 份并发处理 items，保持结果顺序。 */
export async function eachLimited<T>(items: T[], limit: number, work: (item: T) => Promise<void>) {
  let next = 0
  const worker = async () => { while (next < items.length) await work(items[next++]!) }
  await Promise.all(Array.from({ length: Math.min(limit, items.length) }, worker))
}
