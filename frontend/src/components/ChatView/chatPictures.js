/* Every picture an agent posted or looked at in a chat, in conversation order.
 *
 * Read from the messages rather than from what is on screen: older messages
 * may not be loaded, and a folded reply mounts nothing. A picture is
 * `{ key, reference, fallback, alt }`; `key` is the same wherever the picture
 * appears, so one that was viewed and then posted is listed once, and a tapped
 * picture finds its own place. */
import { attachmentIsGalleryImage } from './Attachments.jsx'
import { generatedFilesOf } from './hooks/useGeneratedFiles.js'
import { markdownImages } from './markdown/markdownParser.js'
import { pictureReferenceForSrc } from './markdown/mediaImageSource.js'
import { safeImageHref } from './markdown/InlineContent.jsx'
import { imagePathFromInput, pictureKey, servedImageReference, storedImageReference } from './toolImageResult.js'
import { isViewedImageTool } from './toolActivityLabel.js'
import { toolBlockFailed } from './toolResultFormat.js'

/** A view that failed shows no picture, even when its path names a real chat
 * image: the agent did not see it. Same predicate as ToolBlock's failed row. */
export function viewFailed(tool) {
  return tool?.status !== 'running' && (tool?.status === 'failed' || toolBlockFailed(tool))
}

export function viewedImageName(tool) {
  return imagePathFromInput(tool?.input).split('/').filter(Boolean).pop() || 'Viewed image'
}

/** Where a viewed image can be read from. It loads without a tap, so only this
 * chat's own files are ever asked for; one from another chat (`elsewhere`)
 * shows only the copy its own step kept. That stored copy also survives the
 * file being replaced or deleted. */
export function viewedImageSources(tool, chatId, generatedFiles) {
  if (viewFailed(tool)) return { reference: null, fallback: null, elsewhere: false }
  const resolved = servedImageReference(tool?.input, chatId, {
    files: generatedFiles,
    viewedDigest: tool?.viewed_image_sha256,
    viewedMedia: tool?.viewed_image_media,
    completed: tool?.status === 'done',
  })
  const elsewhere = !!resolved && resolved.chatId !== chatId
  const served = elsewhere ? null : resolved
  const stored = storedImageReference(tool, chatId)
  return { reference: served || stored, fallback: served ? stored : null, elsewhere }
}

function viewedPicture(tool, chatId, generatedFiles) {
  const { reference, fallback } = viewedImageSources(tool, chatId, generatedFiles)
  return reference && {
    key: pictureKey(reference, tool.tool_use_id), reference, fallback, alt: viewedImageName(tool),
  }
}

function postedPicture(href, alt) {
  const reference = pictureReferenceForSrc(safeImageHref(href))
  return reference && { key: pictureKey(reference), reference, fallback: null, alt }
}

function generatedPicture(file, chatId) {
  const reference = { kind: 'generated', chatId, collection: 'generated-files', filename: file.name }
  return { key: pictureKey(reference), reference, fallback: null, alt: file.alt || 'Generated image' }
}

function messagePictures(msg, chatId) {
  if (msg?.role !== 'assistant' || msg.hidden) return []
  const files = generatedFilesOf(msg)
  const images = files.filter(attachmentIsGalleryImage)
  const blocks = msg.blocks?.length ? msg.blocks : [{ type: 'text', content: msg.content }]
  const steps = new Set(blocks.map(block => block?.type === 'tool' && block.tool_use_id).filter(Boolean))
  const pictures = blocks.flatMap(block => {
    if (block?.type === 'text') {
      return markdownImages(block.content || block.text || '').map(({ href, text }) => postedPicture(href, text))
    }
    if (block?.type !== 'tool') return []
    return [
      isViewedImageTool(block) && viewedPicture(block, chatId, files),
      ...images.filter(file => block.tool_use_id && file.source_tool_use_id === block.tool_use_id)
        .map(file => generatedPicture(file, chatId)),
    ]
  })
  const afterAnswer = images.filter(file => !steps.has(file.source_tool_use_id))
    .map(file => generatedPicture(file, chatId))
  return [...pictures, ...afterAnswer].filter(Boolean)
}

/** Each picture once, where it first appeared. */
export function uniquePictures(pictures) {
  const byKey = new Map()
  for (const picture of pictures) if (!byKey.has(picture.key)) byKey.set(picture.key, picture)
  return [...byKey.values()]
}

export function chatPictures(messages, chatId) {
  return uniquePictures((messages || []).flatMap(msg => messagePictures(msg, chatId)))
}
