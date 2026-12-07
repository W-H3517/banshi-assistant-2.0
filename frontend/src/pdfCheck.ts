/** 上传前在浏览器里预检 PDF：只读页数，不渲染页面。后端解析前会按同一上限再查一次。 */
import { getDocument, GlobalWorkerOptions } from 'pdfjs-dist'
import workerUrl from 'pdfjs-dist/build/pdf.worker.min.mjs?url'

GlobalWorkerOptions.workerSrc = workerUrl

export type PdfCheck = { pages: number } | { problem: 'encrypted' | 'broken' }

export async function checkPdf(file: File): Promise<PdfCheck> {
  const data = new Uint8Array(await file.arrayBuffer())
  // 与后端一致：文件须以 %PDF- 开头，PDF.js 对此更宽松。
  if (new TextDecoder().decode(data.subarray(0, 5)) !== '%PDF-') return { problem: 'broken' }
  const task = getDocument({ data, wasmUrl: '/pdfjs/wasm/' })
  try {
    return { pages: (await task.promise).numPages }
  } catch (error) {
    return { problem: (error as Error).name === 'PasswordException' ? 'encrypted' : 'broken' }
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
