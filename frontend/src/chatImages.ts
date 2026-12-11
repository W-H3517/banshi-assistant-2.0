/** 聊天提问附带的图片：在浏览器里先压缩再上传，后端会按同一上限再处理一次。 */

/** 长边上限，与后端 backend/images.py 的 MAX_EDGE 一致。 */
const MAX_EDGE = 2048
const JPEG_QUALITY = 0.85
/** 选择的原图上限：超过的多半是相机原片或扫描大图，提示用户截取后再传。 */
export const MAX_SOURCE_BYTES = 30 * 1024 * 1024

/** 缩到长边不超过 MAX_EDGE，透明部分铺白，转成 JPEG data URI。 */
export async function compressImage(file: File): Promise<string> {
  // imageOrientation: 'from-image' 按 EXIF 摆正手机照片。
  const bitmap = await createImageBitmap(file, { imageOrientation: 'from-image' })
  try {
    const scale = Math.min(1, MAX_EDGE / Math.max(bitmap.width, bitmap.height))
    const canvas = document.createElement('canvas')
    canvas.width = Math.max(1, Math.round(bitmap.width * scale))
    canvas.height = Math.max(1, Math.round(bitmap.height * scale))
    const context = canvas.getContext('2d')!
    context.fillStyle = '#fff'
    context.fillRect(0, 0, canvas.width, canvas.height)
    context.drawImage(bitmap, 0, 0, canvas.width, canvas.height)
    return canvas.toDataURL('image/jpeg', JPEG_QUALITY)
  } finally {
    bitmap.close()
  }
}

/** 消息里图片的地址：刚发送的是本地 data URI，保存后的按 ID 从会话取。 */
export const imageSrc = (conversationId: string | undefined, image: string) =>
  image.startsWith('data:') ? image : `/api/conversations/${conversationId}/images/${image}`
